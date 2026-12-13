"""
RunStore: persistent flow runs, per user.

    <geenii home>/flow-runs/<user>/<run_id>/
      run.json        FlowSnapshot (status, step results, interactions, answers)
      events.ndjson   append-only FlowEvent log
      cancel          present while a cancel was requested from another process

Only one process writes a run (the daemon for API runs, the CLI process for CLI
runs). Readers (routes, `flow logs -f`) tail the files.
"""

import json
import os
import re
import shutil
import threading
import time
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from geenii.flow.errors import FlowError
from geenii.flow.events import END_EVENT_TYPES, FlowEvent
from geenii.flow.flow import FINISHED_RUN_STATUSES, FlowSnapshot

# The user of runs started without one. Matches the user of the server's (stub) authentication,
# so CLI runs show up in the API.
DEFAULT_USER = "user@localhost"
DEFAULT_RETENTION_DAYS = 7

_RUN_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_USER = re.compile(r"[^A-Za-z0-9_.@-]")


def default_store_root() -> Path:
    from geenii.config import geenii_home

    return geenii_home() / "flow-runs"


def run_retention_days() -> float:
    """`flow.run_retention_days` from the user settings (default 7; 0 keeps runs forever)"""
    from geenii.config import read_user_settings

    try:
        value = (read_user_settings().get("flow") or {}).get("run_retention_days", DEFAULT_RETENTION_DAYS)
        return float(value)
    except Exception:
        return DEFAULT_RETENTION_DAYS


class RunNotFound(FlowError, KeyError):
    pass


class RunStore:
    def __init__(self, root: str | Path | None = None, user: str = DEFAULT_USER):
        self.root = Path(root) if root is not None else default_store_root()
        self.user = user
        self.dir = self.root / (_USER.sub("_", user) or "_")
        self._lock = threading.Lock()

    def run_dir(self, run_id: str) -> Path:
        if not _RUN_ID.match(run_id) or run_id in (".", ".."):
            raise FlowError(f"Invalid run id '{run_id}'")
        return self.dir / run_id

    def exists(self, run_id: str) -> bool:
        return (self.run_dir(run_id) / "run.json").is_file()

    # --- snapshots ---

    def save_snapshot(self, snapshot: FlowSnapshot):
        d = self.run_dir(snapshot.context_id)
        d.mkdir(parents=True, exist_ok=True)
        if snapshot.owner is None:
            snapshot = snapshot.model_copy(update={"owner": self.user})
        snapshot.save(d / "run.json")
        (d / "events.ndjson").touch(exist_ok=True)

    create = save_snapshot

    def get(self, run_id: str) -> FlowSnapshot:
        path = self.run_dir(run_id) / "run.json"
        try:
            return FlowSnapshot.load(path)
        except FileNotFoundError:
            raise RunNotFound(f"Unknown run '{run_id}'") from None

    def list(self, flow: str | None = None, status: str | list[str] | None = None) -> list[FlowSnapshot]:
        """Runs, newest first. status: one status or a list of them."""
        if not self.dir.is_dir():
            return []
        statuses = [status] if isinstance(status, str) else status
        runs = []
        for d in self.dir.iterdir():
            path = d / "run.json"
            if not path.is_file():
                continue
            try:
                snap = FlowSnapshot.load(path)
            except Exception:
                continue
            if flow is not None and snap.flow_name != flow:
                continue
            if statuses and snap.status not in statuses:
                continue
            runs.append(snap)
        runs.sort(key=lambda s: s.started_at, reverse=True)
        return runs

    def delete(self, run_id: str):
        d = self.run_dir(run_id)
        if not d.is_dir():
            raise RunNotFound(f"Unknown run '{run_id}'")
        shutil.rmtree(d)

    def purge(self, older_than: timedelta) -> list[str]:
        """Delete finished runs that ended more than older_than ago. Waiting runs are kept. Returns their ids."""
        cutoff = datetime.now(UTC) - older_than
        removed = []
        for snap in self.list(status=list(FINISHED_RUN_STATUSES)):
            ended = snap.finished_at or snap.updated_at
            if ended < cutoff:
                shutil.rmtree(self.run_dir(snap.context_id), ignore_errors=True)
                removed.append(snap.context_id)
        return removed

    def purge_expired(self, days: float | None = None) -> list[str]:
        """Purge by the retention setting (flow.run_retention_days); 0 keeps everything"""
        days = run_retention_days() if days is None else days
        if days <= 0:
            return []
        return self.purge(timedelta(days=days))

    # --- events ---

    def append_event(self, run_id: str, event: FlowEvent):
        path = self.run_dir(run_id) / "events.ndjson"
        line = event.to_json() + "\n"
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as f:
                f.write(line)
                f.flush()

    def read_events(self, run_id: str, after_seq: int = 0) -> list[FlowEvent]:
        path = self.run_dir(run_id) / "events.ndjson"
        if not path.is_file():
            if not self.exists(run_id):
                raise RunNotFound(f"Unknown run '{run_id}'")
            return []
        events = []
        with open(path) as f:
            for line in f:
                event = _parse_event(line)
                if event is not None and event.seq > after_seq:
                    events.append(event)
        return events

    def last_seq(self, run_id: str) -> int:
        events = self.read_events(run_id)
        return events[-1].seq if events else 0

    def follow_events(
        self,
        run_id: str,
        after_seq: int = 0,
        poll: float = 0.2,
        until_end: bool = True,
        timeout: float | None = None,
    ) -> Generator[FlowEvent, None, None]:
        """
        Tail the event log from after_seq. Stops after an end event (run.finished / run.waiting) if
        until_end, or when the run isn't active and has no more events, or after timeout seconds.
        """
        path = self.run_dir(run_id) / "events.ndjson"
        if not self.exists(run_id):
            raise RunNotFound(f"Unknown run '{run_id}'")
        deadline = time.monotonic() + timeout if timeout else None
        position = 0
        partial = ""
        last_pass = False
        while True:
            got = False
            if path.is_file():
                with open(path) as f:
                    f.seek(position)
                    chunk = f.read()
                    position = f.tell()
                lines = (partial + chunk).split("\n")
                partial = lines.pop()
                for line in lines:
                    event = _parse_event(line)
                    if event is None or event.seq <= after_seq:
                        continue
                    after_seq = event.seq
                    got = True
                    yield event
                    if until_end and event.type in END_EVENT_TYPES:
                        return
            if deadline is not None and time.monotonic() >= deadline:
                return
            if got:
                continue
            if last_pass:
                return
            snap = self.get(run_id)
            if snap.status not in ("running", "queued") or not _pid_alive(snap.pid):
                # nothing more will be written (finished, waiting or crashed): read once more, then stop
                last_pass = True
                continue
            time.sleep(poll)

    # --- cancel requests from other processes ---

    def request_cancel(self, run_id: str):
        (self.run_dir(run_id) / "cancel").touch()

    def cancel_requested(self, run_id: str) -> bool:
        return (self.run_dir(run_id) / "cancel").exists()

    def clear_cancel(self, run_id: str):
        try:
            (self.run_dir(run_id) / "cancel").unlink()
        except FileNotFoundError:
            pass


def _parse_event(line: str) -> FlowEvent | None:
    line = line.strip()
    if not line:
        return None
    try:
        return FlowEvent.model_validate(json.loads(line))
    except Exception:
        return None


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def parse_duration(text: str) -> timedelta:
    """'3d', '12h', '30m', '45s', '2w' or a number of days"""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*", text)
    if not m:
        raise ValueError(f"Invalid duration '{text}' (e.g. 3d, 12h, 30m)")
    value, unit = float(m.group(1)), m.group(2) or "d"
    return timedelta(**{{"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[unit]: value})

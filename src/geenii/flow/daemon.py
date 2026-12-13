"""
FlowRunnerService: runs flows in the geenii daemon.

- API runs: routes send the flow definition and the run parameters (`flow.start`); the
  run executes in a thread of the daemon and writes to the user's RunStore, where the
  routes read its snapshot and events. `flow.answer`, `flow.cancel` and `flow.resume`
  work on runs of this service (answers reach a step that blocks for a tool approval
  right away) and on waiting runs in the store.
- At most `max_concurrent` runs execute at the same time; further runs are saved as
  `queued` and start in order when a run ends.
- On start, runs left `running` by a crashed process are marked failed ("interrupted"),
  and expired runs are purged; the purge repeats once a day.
- Cron and watch triggers of the flows in the user's flow dir (and the project flow
  dirs clients register with `flow.reload_triggers`) start runs.

The DaemonClient protocol is request/response, so nothing is streamed through the socket.
"""

import logging
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from geenii.flow import events as ev
from geenii.flow.errors import FlowError
from geenii.flow.events import FlowEvent
from geenii.flow.flow import Flow, FlowSnapshot
from geenii.flow.runner import FlowRunner, new_run_id
from geenii.flow.service.base import ServiceSpec
from geenii.flow.store import DEFAULT_USER, RunStore, default_store_root
from geenii.flow.triggers import changed_files, next_cron_time, watched_files

logger = logging.getLogger(__name__)

DEFAULT_MAX_CONCURRENT = 4
PURGE_INTERVAL = timedelta(days=1)
TRIGGER_RESCAN_SECONDS = 60


def user_flow_dir() -> str:
    """The user's flow dir (the daemon is per user; project dirs are added by clients)"""
    from geenii.config import GEENII_USER_HOME

    return str(Path(GEENII_USER_HOME, ".geenii", "flows").resolve())


def max_concurrent_setting() -> int:
    """The `flow.max_concurrent_runs` user setting (default 4)"""
    from geenii.config import read_user_settings

    try:
        value = (read_user_settings().get("flow") or {}).get("max_concurrent_runs", DEFAULT_MAX_CONCURRENT)
        return max(1, int(value))
    except Exception:
        return DEFAULT_MAX_CONCURRENT


class _Trigger:
    """Runtime state of a cron or watch trigger"""

    def __init__(self, key: str, flow_path: str, flow_name: str, spec, index: int):
        self.key = key
        self.flow_path = flow_path
        self.flow_name = flow_name
        self.spec = spec
        self.name = spec.name(index)
        self.next_run: datetime | None = None
        self.files: dict[str, float] | None = None
        self.next_check = 0.0
        self.last_run_id: str | None = None
        self.last_fired: datetime | None = None
        self.error: str | None = None

    def info(self) -> dict:
        return {
            "flow": self.flow_name,
            "path": self.flow_path,
            "trigger": self.name,
            "kind": self.spec.kind,
            "cron": self.spec.cron,
            "watch": self.spec.watch,
            "next_run": self.next_run.isoformat() if self.next_run else None,
            "last_fired": self.last_fired.isoformat() if self.last_fired else None,
            "last_run_id": self.last_run_id,
            "error": self.error,
        }


class FlowRunnerService:
    def __init__(
        self,
        store_root: str | Path | None = None,
        *,
        max_concurrent: int | None = None,
        flow_dirs: list[str] | None = None,
        tick: float = 1.0,
        triggers: bool = True,
    ):
        self.store_root = Path(store_root) if store_root is not None else default_store_root()
        self.max_concurrent = max_concurrent or max_concurrent_setting()
        self.tick = tick
        self.triggers_enabled = triggers
        self._flow_dirs = flow_dirs  # None: the user's flow dir
        self._extra_dirs: list[str] = []
        self._runners: dict[str, FlowRunner] = {}
        self._queue: deque[dict] = deque()
        self._lock = threading.RLock()
        self._triggers: dict[str, _Trigger] = {}
        self._last_scan = 0.0
        self._last_purge: datetime | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- lifecycle ---

    def start(self) -> dict:
        interrupted = self.mark_interrupted()
        purged = self.purge()
        if self.triggers_enabled:
            self.reload_triggers()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="flow-runner-service", daemon=True)
        self._thread.start()
        logger.info(
            "Flow runner started (%d interrupted run(s) marked failed, %d purged, %d trigger(s))",
            len(interrupted),
            len(purged),
            len(self._triggers),
        )
        return {"interrupted": interrupted, "purged": purged}

    def stop(self, timeout: float = 5.0):
        """Stop the loop and cancel the active runs"""
        self._stop.set()
        with self._lock:
            runners = list(self._runners.values())
            self._queue.clear()
        for runner in runners:
            for run_id in runner.active_runs():
                try:
                    runner.cancel(run_id, "daemon stopped")
                except Exception as e:
                    logger.warning("Cannot cancel flow run %s: %s", run_id, e)
        deadline = time.monotonic() + timeout
        for runner in runners:
            for run_id in runner.active_runs():
                runner.wait(run_id, max(0.0, deadline - time.monotonic()))
        if self._thread is not None:
            self._thread.join(timeout=2)

    # --- runners and stores ---

    def store(self, user: str | None = None) -> RunStore:
        return RunStore(self.store_root, user=user or DEFAULT_USER)

    def runner(self, user: str | None = None) -> FlowRunner:
        user = user or DEFAULT_USER
        with self._lock:
            runner = self._runners.get(user)
            if runner is None:
                runner = FlowRunner(self.store(user), live_answers=True)
                self._runners[user] = runner
            return runner

    def _users(self) -> list[str]:
        if not self.store_root.is_dir():
            return []
        users = set(self._runners)
        for d in self.store_root.iterdir():
            if d.is_dir():
                users.add(d.name)
        return sorted(users)

    def active_count(self) -> int:
        with self._lock:
            return sum(len(r.active_runs()) for r in self._runners.values())

    def mark_interrupted(self) -> list[str]:
        marked = []
        for user in self._users():
            marked += self.runner(user).mark_interrupted()
        return marked

    def purge(self) -> list[str]:
        removed = []
        for user in self._users():
            try:
                removed += self.store(user).purge_expired()
            except Exception as e:
                logger.warning("Purging flow runs of %s failed: %s", user, e)
        self._last_purge = datetime.now(UTC)
        return removed

    # --- RPC ---

    def start_run(
        self,
        definition: dict,
        *,
        user: str | None = None,
        flow_path: str | None = None,
        input_data: Any = None,
        variables: dict | None = None,
        env: dict[str, str] | None = None,
        breakpoints: list[str] | None = None,
        max_workers: int | None = None,
        run_id: str | None = None,
        shared_services: dict[str, dict] | None = None,
        trigger: dict | None = None,
    ) -> dict:
        """Start (or queue) a run of the flow DEFINITION. Returns {run_id, status}."""
        flow = Flow.from_dict(definition)
        flow.execution_order()  # invalid graphs are refused right away
        for step_id in breakpoints or []:
            if flow.get_step(step_id) is None:
                raise ValueError(f"Breakpoint at unknown step '{step_id}'")
        run_id = run_id or new_run_id()
        store = self.store(user)
        if store.exists(run_id):
            raise ValueError(f"Run '{run_id}' already exists")
        request = {
            "user": user or DEFAULT_USER,
            "definition": definition,
            "flow_path": flow_path,
            "input_data": input_data,
            "variables": variables or {},
            "env": env or {},
            "breakpoints": breakpoints or [],
            "max_workers": max_workers,
            "run_id": run_id,
            "shared_services": shared_services,
            "trigger": trigger,
        }
        with self._lock:
            if self.active_count() >= self.max_concurrent or self._queue:
                self._save_queued(store, flow, request)
                self._queue.append(request)
                return {"run_id": run_id, "status": "queued"}
            self._launch(request, flow)
        return {"run_id": run_id, "status": "running"}

    def answer(self, run_id: str, interaction_id: str, answer: Any, *, user: str | None = None, resume: bool = True):
        result = self.runner(user).answer(run_id, interaction_id, answer, resume=resume, background=True)
        return {"run_id": run_id, "result": result}

    def cancel(self, run_id: str, *, user: str | None = None, reason: str = "cancelled") -> dict:
        with self._lock:
            for request in list(self._queue):
                if request["run_id"] == run_id and request["user"] == (user or DEFAULT_USER):
                    self._queue.remove(request)
        return {"run_id": run_id, "result": self.runner(user).cancel(run_id, reason)}

    def resume(
        self,
        run_id: str,
        *,
        user: str | None = None,
        definition: dict | None = None,
        force: bool = False,
        rerun_failed: bool = True,
    ) -> dict:
        flow = Flow.from_dict(definition) if definition is not None else None
        self.runner(user).resume(run_id, flow=flow, force=force, rerun_failed=rerun_failed, background=True)
        return {"run_id": run_id, "status": "running"}

    def status(self) -> dict:
        with self._lock:
            active = [{"user": u, "run_id": r} for u, runner in self._runners.items() for r in runner.active_runs()]
            queued = [{"user": q["user"], "run_id": q["run_id"]} for q in self._queue]
            triggers = [t.info() for t in self._triggers.values()]
        return {
            "max_concurrent": self.max_concurrent,
            "active": active,
            "queued": queued,
            "triggers": triggers,
            "flow_dirs": self.flow_dirs(),
            "last_purge": self._last_purge.isoformat() if self._last_purge else None,
        }

    # --- queue ---

    def _save_queued(self, store: RunStore, flow: Flow, request: dict):
        now = datetime.now(UTC)
        store.save_snapshot(
            FlowSnapshot(
                context_id=request["run_id"],
                flow=flow.to_dict(),
                input=request["input_data"],
                status="queued",
                started_at=now,
                updated_at=now,
                pending=[s.id for s in flow.steps],
                flow_name=flow.name,
                flow_version=flow.version_hash(),
                flow_path=request["flow_path"],
                vars=request["variables"],
                breakpoints=request["breakpoints"],
                trigger=request["trigger"],
                pid=_pid(),
            )
        )
        store.append_event(
            request["run_id"],
            FlowEvent(
                seq=1,
                ts=now,
                run_id=request["run_id"],
                type=ev.RUN_QUEUED,
                data={"flow": flow.name, "position": len(self._queue) + 1},
            ),
        )

    def _launch(self, request: dict, flow: Flow | None = None):
        flow = flow or Flow.from_dict(request["definition"])
        shared = request.get("shared_services")
        runner = self.runner(request["user"])
        runner.start(
            flow,
            request["input_data"],
            variables=request["variables"],
            env=request["env"],
            breakpoints=request["breakpoints"],
            run_id=request["run_id"],
            max_workers=request["max_workers"],
            background=True,
            flow_path=request["flow_path"],
            trigger=request["trigger"],
            shared_services=(
                {k: ServiceSpec.model_validate(v) for k, v in shared.items()} if shared is not None else None
            ),
        )

    def drain_queue(self) -> list[str]:
        """Start queued runs while there is capacity. Returns the started run ids."""
        started = []
        with self._lock:
            while self._queue and self.active_count() < self.max_concurrent:
                request = self._queue.popleft()
                try:
                    snap = self.store(request["user"]).get(request["run_id"])
                    if snap.status != "queued":
                        continue  # cancelled while queued
                    self._launch(request)
                    started.append(request["run_id"])
                except Exception as e:
                    logger.warning("Cannot start queued flow run %s: %s", request["run_id"], e)
        return started

    # --- triggers ---

    def flow_dirs(self) -> list[str]:
        dirs = list(self._flow_dirs) if self._flow_dirs is not None else [user_flow_dir()]
        return list(dict.fromkeys(dirs + self._extra_dirs))

    def reload_triggers(self, dirs: list[str] | None = None) -> list[dict]:
        """Rescan the flow dirs for cron and watch triggers (DIRS: project flow dirs to add)"""
        from geenii.flows import FlowRegistry

        for d in dirs or []:
            path = str(Path(d).expanduser().resolve())
            if path not in self._extra_dirs:
                self._extra_dirs.append(path)
        registry = FlowRegistry()
        for d in self.flow_dirs():
            registry.load_all_from_dir(d)
        found: dict[str, _Trigger] = {}
        for spec in registry.unique():
            try:
                flow = Flow.from_file(spec.filepath)
            except Exception as e:
                logger.warning("Cannot read flow %s for its triggers: %s", spec.filepath, e)
                continue
            for i, t in enumerate(flow.triggers):
                if not t.enabled or t.kind == "webhook":
                    continue
                key = f"{spec.filepath}#{t.name(i)}"
                trigger = _Trigger(key, spec.filepath, flow.name, t, i)
                old = self._triggers.get(key)
                if old is not None and old.spec == t:
                    trigger = old  # keep its schedule and file state
                found[key] = trigger
        with self._lock:
            self._triggers = found
        self._last_scan = time.monotonic()
        return [t.info() for t in found.values()]

    def check_triggers(self, now: datetime | None = None) -> list[str]:
        """Fire the triggers that are due. Returns the started run ids."""
        now = now or datetime.now().astimezone()
        started = []
        with self._lock:
            triggers = list(self._triggers.values())
        for t in triggers:
            try:
                if t.spec.kind == "cron":
                    if t.next_run is None:
                        t.next_run = next_cron_time(t.spec.cron, now)
                    elif now >= t.next_run:
                        t.next_run = next_cron_time(t.spec.cron, now)
                        started.append(self._fire(t, t.spec.input))
                elif t.spec.kind == "watch":
                    if time.monotonic() < t.next_check:
                        continue
                    t.next_check = time.monotonic() + t.spec.interval
                    files = watched_files(t.spec.watch or [])
                    if t.files is None:
                        t.files = files  # the first check only records the state
                        continue
                    changed = changed_files(t.files, files)
                    t.files = files
                    if changed:
                        input_data = t.spec.input if t.spec.input is not None else {"changed": changed}
                        started.append(self._fire(t, input_data, changed=changed))
                t.error = None
            except Exception as e:
                t.error = str(e)
                logger.warning("Flow trigger %s failed: %s", t.key, e)
        return started

    def _fire(self, t: _Trigger, input_data: Any, **extra: Any) -> str:
        flow = Flow.from_file(t.flow_path)
        result = self.start_run(
            flow.to_dict(),
            flow_path=t.flow_path,
            input_data=input_data,
            variables=dict(t.spec.vars),
            env=dict(t.spec.env),
            trigger={"type": t.spec.kind, "id": t.name, **extra},
        )
        t.last_run_id = result["run_id"]
        t.last_fired = datetime.now(UTC)
        logger.info("Flow trigger %s started run %s", t.key, result["run_id"])
        return result["run_id"]

    # --- loop ---

    def _loop(self):
        while not self._stop.wait(self.tick):
            try:
                self.drain_queue()
                if self.triggers_enabled:
                    if time.monotonic() - self._last_scan >= TRIGGER_RESCAN_SECONDS:
                        self.reload_triggers()
                    self.check_triggers()
                if self._last_purge is None or datetime.now(UTC) - self._last_purge >= PURGE_INTERVAL:
                    self.purge()
            except Exception:
                logger.exception("Flow runner loop failed")


def _pid() -> int:
    import os

    return os.getpid()


def rpc_error(e: Exception) -> Exception:
    """Map flow errors to the exception types the daemon helper turns into HTTP statuses"""
    from geenii.flow.interaction import InvalidAnswer
    from geenii.flow.store import RunNotFound

    if isinstance(e, RunNotFound):
        return KeyError(str(e))
    if isinstance(e, (InvalidAnswer, ValueError)):
        return ValueError(str(e))
    if isinstance(e, FlowError):
        return RuntimeError(str(e))
    return e

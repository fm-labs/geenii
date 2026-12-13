"""
Triggers: start a flow on a schedule, on a webhook call, or when files change.

    triggers:
      - cron: "0 7 * * 1-5"           # every weekday at 7:00 (the daemon's local time)
        input: {report: daily}
      - webhook: true                 # POST /api/v1/flows/<name>/trigger
        secret: HOOK_TOKEN            # a declared secret; the caller sends it as X-Geenii-Token (or ?token=)
      - watch: ["~/inbox/*.csv"]      # globs; checked every `interval` seconds
        interval: 10

Cron and watch triggers run in the daemon (FlowRunnerService), for the flows in the
user's flow dir and the project flow dirs clients register. The run input of a watch
trigger is {"changed": [paths]} unless `input` is set.
"""

import glob
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pydantic
from croniter import croniter

logger = logging.getLogger(__name__)


class TriggerSpec(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    id: str | None = pydantic.Field(None, description="Name of the trigger (default: its kind and index)")
    enabled: bool = True
    cron: str | None = pydantic.Field(None, description="Cron expression (5 fields)")
    webhook: bool = pydantic.Field(False, description="Start the flow by POST /flows/{name}/trigger")
    secret: str | None = pydantic.Field(None, description="Webhook: name of a declared secret the caller must send")
    watch: list[str] | None = pydantic.Field(None, description="File globs; the flow starts when one changes")
    interval: float = pydantic.Field(5.0, gt=0, description="Watch: seconds between checks")
    input: Any = None
    vars: dict[str, Any] = {}
    env: dict[str, str] = {}

    @pydantic.field_validator("watch", mode="before")
    @classmethod
    def _watch_list(cls, v: Any) -> Any:
        return [v] if isinstance(v, str) else v

    @pydantic.model_validator(mode="after")
    def _one_kind(self):
        kinds = [k for k in ("cron", "webhook", "watch") if getattr(self, k)]
        if len(kinds) != 1:
            raise ValueError("a trigger needs exactly one of cron, webhook, watch")
        if self.cron and not croniter.is_valid(self.cron):
            raise ValueError(f"invalid cron expression '{self.cron}'")
        if self.secret and not self.webhook:
            raise ValueError("secret is only for webhook triggers")
        return self

    @property
    def kind(self) -> str:
        return "cron" if self.cron else "webhook" if self.webhook else "watch"

    def name(self, index: int) -> str:
        return self.id or f"{self.kind}{index}"


def next_cron_time(expression: str, after: datetime) -> datetime:
    return croniter(expression, after).get_next(datetime)


def watched_files(patterns: list[str]) -> dict[str, float]:
    """The files matching the globs, with their modification times"""
    files: dict[str, float] = {}
    for pattern in patterns:
        for path in glob.glob(os.path.expanduser(pattern), recursive=True):
            p = Path(path)
            try:
                if p.is_file():
                    files[str(p.resolve())] = p.stat().st_mtime
            except OSError:
                continue
    return files


def changed_files(before: dict[str, float], after: dict[str, float]) -> list[str]:
    """Files that are new or modified (not deleted ones)"""
    return sorted(path for path, mtime in after.items() if before.get(path) != mtime)

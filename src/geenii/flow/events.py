"""
The events a flow run emits.

FlowEvent is the one model for everything a run emits: engine events
(`run.*`, `step.started`, `step.finished`, `step.skipped`, `interaction.*`) and
the events processors yield (a processor's StepEvent "log" becomes "step.log").
Each event has a per-run sequence number, so readers can resume after `seq`.
Event types are the contract between engine, routes and UI; see
docs/developer-guide/flow.md.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pydantic

# Engine event types
RUN_STARTED = "run.started"
RUN_RESUMED = "run.resumed"
RUN_WAITING = "run.waiting"
RUN_FINISHED = "run.finished"
RUN_WARNING = "run.warning"
STEP_STARTED = "step.started"
STEP_FINISHED = "step.finished"
STEP_SKIPPED = "step.skipped"
STEP_RETRY = "step.retry"
STEP_LLM = "step.llm"
STEP_TOOL_CALL = "step.tool_call"
STEP_SUBFLOW = "step.subflow"
RUN_QUEUED = "run.queued"
INTERACTION_REQUESTED = "interaction.requested"
INTERACTION_ANSWERED = "interaction.answered"

# A stream of a run's events ends with one of these (until the run is resumed)
END_EVENT_TYPES = (RUN_FINISHED, RUN_WAITING)

# Values in step.started's resolved config longer than this are truncated
MAX_EVENT_VALUE_LENGTH = 2000


@dataclass
class StepEvent:
    """What processors yield while they work. The engine turns it into a FlowEvent of type "step.<type>"."""

    type: str
    data: Any = None
    step_id: str | None = None


class FlowEvent(pydantic.BaseModel):
    seq: int
    ts: datetime
    run_id: str
    type: str
    step_id: str | None = None
    attempt: int | None = None  # step attempt (re-runs after resume count up)
    parent_run_id: str | None = None  # sub-flows
    data: Any = None

    def to_json(self) -> str:
        return self.model_dump_json(fallback=str)


def truncate(value: Any, limit: int = MAX_EVENT_VALUE_LENGTH) -> Any:
    """Shorten long strings inside value (for events that carry resolved configs)"""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"... ({len(value) - limit} more characters)"
    if isinstance(value, dict):
        return {k: truncate(v, limit) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [truncate(v, limit) for v in value]
    return value

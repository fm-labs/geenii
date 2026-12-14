"""
Flow: run steps as a DAG, passing each step's output to the steps it depends on.

A flow is a set of FlowStepSpecs (the nodes) and FlowEdges (the order). Each
spec names a processor (a registered name like "echo", or
"package.module:ClassName") that handles the step, a unique id and a config. Edges are added with
Flow.add_edge() or inferred from a step's ``depends_on`` list. Steps are never
wired automatically: a step without edges is an independent root.

A step starts once all its predecessors have finished. With max_workers=1 (the
default) steps run one at a time in the calling thread, in topological order
(ties keep insertion order). With max_workers > 1, independent steps run in
parallel in a thread pool. A step's input is the flow input if it has no predecessors, the predecessor's
output if it has one, or a dict {step_id: output} if it has several.

A failed step (with ``on_error: stop``, the default) skips its descendants;
independent branches still finish. ``fail_fast: true`` stops the whole flow
instead. ``on_error: continue`` passes None to the dependents.

String values in a step config may reference earlier results with ``${...}``:

- ``${input}``            the flow input
- ``${vars.name}``        a flow variable
- ``${env.NAME}``         an env var the flow declares under ``env:``
- ``${secrets.NAME}``     a secret the flow declares under ``secrets:`` (masked in events and snapshots)
- ``${services.id.key}``  a value of a service
- ``${step0}``            the whole output of step "step0"
- ``${step0.stdout}``     a field of it (dict keys, attributes and list indexes)
- ``${foreach.item}``     the current item of a step with ``foreach:`` (and ``${foreach.index}``)

A string that is exactly one reference gets the raw value, otherwise the
references are interpolated as text. Use ``$${`` for a literal ``${``.

Steps can have a condition (``when:``, see geenii.flow.expr; a step whose condition is
false is skipped and counts as finished for its dependents), retries
(``retry: {attempts: 3, delay: 2, backoff: 2}``) and a loop (``foreach: ${a.items}``:
the step runs once per item and its output is the list of outputs).
"""

import hashlib
import importlib
import inspect
import json
import logging
import os
import re
import threading
import time
import tomllib
import traceback
import uuid
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

import jsonschema
import pydantic
import tomli_w
import yaml

from geenii.flow import events as ev
from geenii.flow.errors import (
    FlowAborted,
    FlowCancelled,
    FlowDefinitionError,
    FlowError,
    FlowSuspended,
)
from geenii.flow.events import FlowEvent, StepEvent, truncate
from geenii.flow.expr import ExpressionError
from geenii.flow.expr import check as check_expression
from geenii.flow.expr import is_true
from geenii.flow.interaction import Interaction, Responder, validate_answer
from geenii.flow.policy import FlowPolicy
from geenii.flow.secrets import (
    MASK,
    Redactor,
    SecretDecls,
    get_secret_provider,
    parse_env_decls,
    parse_secret_decls,
)
from geenii.flow.service.base import FlowService, ServiceManager, ServiceSpec
from geenii.flow.triggers import TriggerSpec

logger = logging.getLogger(__name__)

# names that `${...}` references use for something other than a step
RESERVED_IDS = {"input", "vars", "env", "secrets", "services", "foreach"}
# reference roots that a step of the same name overrides (added later; existing flows may use them as step ids)
SOFT_REFERENCE_ROOTS = {"now"}


def now_values() -> dict[str, Any]:
    """${now.ts} (epoch seconds), ${now.iso}, ${now.date}; ${now} alone is the ISO time (UTC)"""
    current = datetime.now(UTC)
    return {"ts": int(current.timestamp()), "iso": current.isoformat(timespec="seconds"), "date": current.date().isoformat()}
# cause of a step skipped because its `when:` condition is false (it counts as finished)
WHEN_FALSE = "when: false"
YAML_SUFFIXES = (".yaml", ".yml")

StepStatus = Literal["success", "failed", "aborted", "skipped", "cancelled", "waiting", "pending"]
RunStatus = Literal["queued", "running", "waiting", "success", "failed", "aborted", "cancelled"]
FINISHED_RUN_STATUSES = ("success", "failed", "aborted", "cancelled")


# --- definition ---


class RetrySpec(pydantic.BaseModel):
    """Retries of a failed step: `attempts` in total, waiting `delay` seconds, times `backoff` after each retry"""

    model_config = pydantic.ConfigDict(extra="forbid")

    attempts: int = pydantic.Field(3, ge=1, description="Attempts in total (1: no retry)")
    delay: float = pydantic.Field(1.0, ge=0, description="Seconds before the first retry")
    backoff: float = pydantic.Field(1.0, ge=1, description="Factor for the delay after each retry")
    max_delay: float | None = pydantic.Field(None, gt=0, description="Upper limit of the delay")

    def delay_before(self, attempt: int) -> float:
        """The delay before attempt number `attempt` (2 = the first retry)"""
        delay = self.delay * (self.backoff ** max(0, attempt - 2))
        return min(delay, self.max_delay) if self.max_delay else delay


class FlowStepSpec(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    id: str
    processor: str
    name: str | None = pydantic.Field(None, description="Display name (for UIs)")
    description: str | None = None
    config: dict[str, Any] = {}
    on_error: Literal["stop", "continue"] = "stop"
    # ids of steps this step runs after; each one adds an edge (dependency_id -> id)
    depends_on: list[str] = []
    timeout: float | None = pydantic.Field(None, gt=0, description="Cancel the step after this many seconds")
    pause_before: bool = pydantic.Field(False, description="Ask for approval before the step runs (a breakpoint)")
    when: Any = pydantic.Field(None, description="Condition; the step is skipped if it is false")
    retry: RetrySpec | None = pydantic.Field(None, description="Retry the step if it fails")
    foreach: Any = pydantic.Field(None, description="Run the step once per item (a list or a ${...} reference)")

    @pydantic.field_validator("retry", mode="before")
    @classmethod
    def _retry_int(cls, v: Any) -> Any:
        return {"attempts": v} if isinstance(v, int) and not isinstance(v, bool) else v

    @pydantic.field_validator("depends_on", mode="before")
    @classmethod
    def _depends_on_as_list(cls, v: Any) -> Any:
        if v is None:
            return []
        return [v] if isinstance(v, str) else v

    @pydantic.field_validator("config", mode="before")
    @classmethod
    def _config_none(cls, v: Any) -> Any:
        return {} if v is None else v


class FlowEdge(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    from_step: str
    to_step: str


class FlowDefinition(pydantic.BaseModel):
    """The top level of a flow file. Unknown keys are errors."""

    model_config = pydantic.ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    version: str | None = None
    inputs: dict[str, Any] | None = pydantic.Field(None, description="JSON schema of the flow input")
    output: Any = pydantic.Field(None, description="The flow output, e.g. ${stepX.field}")
    vars: dict[str, Any] = {}
    env: dict[str, str | None] = {}
    secrets: SecretDecls = {}
    services: dict[str, ServiceSpec] = {}
    policy: FlowPolicy | None = None
    max_workers: int = pydantic.Field(1, ge=1)
    fail_fast: bool = False
    edges: list[FlowEdge] = []
    steps: list[FlowStepSpec] = []
    triggers: list[TriggerSpec] = pydantic.Field([], description="Start the flow on a schedule, webhook or file change")
    layout: Any = pydantic.Field(None, description="Editor data (node positions); ignored by the engine")

    @pydantic.field_validator("version", mode="before")
    @classmethod
    def _version(cls, v: Any) -> Any:
        return str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v

    @pydantic.field_validator("env", mode="before")
    @classmethod
    def _env(cls, v: Any) -> Any:
        return parse_env_decls(v)

    @pydantic.field_validator("secrets", mode="before")
    @classmethod
    def _secrets(cls, v: Any) -> Any:
        return parse_secret_decls(v)

    @pydantic.field_validator("services", mode="before")
    @classmethod
    def _services(cls, v: Any) -> Any:
        if v is None:
            return {}
        if isinstance(v, dict):
            return {k: {} if s is None else s for k, s in v.items()}
        return v

    @pydantic.field_validator("vars", mode="before")
    @classmethod
    def _vars(cls, v: Any) -> Any:
        return {} if v is None else v

    @pydantic.field_validator("steps", "triggers", mode="before")
    @classmethod
    def _steps(cls, v: Any) -> Any:
        return [] if v is None else v

    @pydantic.field_validator("edges", mode="before")
    @classmethod
    def _edges(cls, v: Any) -> Any:
        if v is None:
            return []
        if isinstance(v, list):
            return [
                {"from_step": e[0], "to_step": e[1]} if isinstance(e, (list, tuple)) and len(e) == 2 else e for e in v
            ]
        return v


class Diagnostic(pydantic.BaseModel):
    """A problem found by Flow.validate() (or while loading a definition)"""

    severity: Literal["error", "warning"]
    message: str
    step_id: str | None = None
    path: str | None = None  # dotted path in the definition, e.g. "steps.2.config.url"

    def __str__(self) -> str:
        return self.message


def _loc(loc: tuple) -> str:
    return ".".join(str(p) for p in loc)


def diagnostics_from_validation_error(e: pydantic.ValidationError, prefix: str = "") -> list[Diagnostic]:
    result = []
    for err in e.errors():
        path = _loc(((prefix,) if prefix else ()) + tuple(err["loc"]))
        result.append(Diagnostic(severity="error", message=f"{path}: {err['msg']}" if path else err["msg"], path=path))
    return result


# --- results and snapshots ---


class StepResult(pydantic.BaseModel):
    step_id: str
    status: StepStatus
    output: Any = None
    error: str | None = None
    duration: float = 0.0
    attempt: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    waiting_for: str | None = None  # interaction id, for status "waiting"
    cause: str | None = None  # why it was skipped


class FlowResult(pydantic.BaseModel):
    name: str
    context_id: str | None = None  # FlowContext.id of the run
    status: RunStatus
    steps: list[StepResult]
    output: Any = None  # the `output:` of the flow, or the output of the leaf step(s)
    error: str | None = None  # a run-level error (e.g. invalid input)
    interactions: list[Interaction] = []  # pending interactions of a waiting run

    def get(self, step_id: str) -> StepResult | None:
        return next((r for r in self.steps if r.step_id == step_id), None)


class FlowSnapshot(pydantic.BaseModel):
    """
    State of a flow run: the flow definition, the input and the results so far.
    Written by Flow.run(snapshot=...) while the flow runs and when it ends. Secret values are masked.
    """

    context_id: str  # FlowContext.id of the run
    flow: dict  # Flow.to_dict()
    input: Any = None
    status: RunStatus
    started_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None
    steps: list[StepResult] = []  # finished (and, at the end, skipped) steps, in execution order
    running: list[str] = []
    pending: list[str] = []
    flow_name: str | None = None
    flow_version: str | None = None  # Flow.version_hash() of the definition
    flow_path: str | None = None  # file the flow was loaded from
    owner: str | None = None
    parent_run_id: str | None = None
    vars: dict[str, Any] = {}
    env: dict[str, str | None] = {}  # the declared env as resolved (secrets masked)
    env_overrides: dict[str, str] = {}  # env given when the run started (secrets masked)
    breakpoints: list[str] = []
    interactions: list[Interaction] = []  # every interaction requested so far
    answers: dict[str, Any] = {}  # by interaction id (secret answers masked)
    attempts: dict[str, int] = {}
    output: Any = None
    error: str | None = None
    pid: int | None = None  # process executing the run
    trigger: dict | None = None  # what started the run (e.g. {"type": "cron", "id": "cron0"})

    @property
    def run_id(self) -> str:
        return self.context_id

    def get(self, step_id: str) -> StepResult | None:
        return next((r for r in self.steps if r.step_id == step_id), None)

    @property
    def pending_interactions(self) -> list[Interaction]:
        return [i for i in self.interactions if i.id not in self.answers]

    def to_flow(self) -> "Flow":
        return Flow.from_dict(self.flow)

    def to_json(self, indent: int | None = 2) -> str:
        # input and vars are stored as is and may not be JSON serializable: they fall back to str()
        return json.dumps(self.model_dump(mode="json", fallback=str), indent=indent)

    def save(self, path: str | Path):
        """Write the snapshot as JSON. The file is replaced atomically, so readers never see a partial file."""
        path = Path(path)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(self.to_json() + "\n")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str | Path) -> "FlowSnapshot":
        return cls.model_validate_json(Path(path).read_text())


# --- context ---


class FlowContext:
    """
    Run state shared by all steps of one flow run.

    With parallel execution, steps call into the context from worker threads:
    results are only written by the runner thread, and events are delivered
    to on_event one at a time. Processors get a StepContext, which adds the
    step's own id, attempt and cancel flag.
    """

    def __init__(
        self,
        flow_name: str,
        input_data: Any = None,
        variables: dict | None = None,
        on_event: Callable[[FlowEvent], None] | None = None,
        context_id: str | None = None,
        *,
        env_decls: dict[str, str | None] | None = None,
        process_env: dict[str, str] | None = None,
        secret_decls: SecretDecls | None = None,
        services: dict[str, ServiceSpec] | None = None,
        shared_services: dict[str, ServiceSpec] | Callable[[], dict[str, ServiceSpec]] | None = None,
        responder: Responder | None = None,
        answers: dict[str, Any] | None = None,
        live_answers: bool = False,
        policy: FlowPolicy | None = None,
        parent_run_id: str | None = None,
        seq_start: int = 0,
    ):
        # unique id of the run; generated unless given
        self.id = context_id or uuid.uuid4().hex
        self.flow_name = flow_name
        self.input = input_data
        self.vars = dict(variables or {})
        self.results: dict[str, Any] = {}
        self.logger = logging.getLogger(f"{__name__}.{flow_name}")
        self.env_decls = dict(env_decls or {})
        self.process_env = dict(os.environ if process_env is None else process_env)
        self.secret_decls = dict(secret_decls or {})
        self.redactor = Redactor()
        self.services = ServiceManager(self, services, shared_services)
        self.policy = policy
        self.parent_run_id = parent_run_id
        # interactions: requested ones by id, and the answers (from a resumed snapshot or given live)
        self.responder = responder
        self.live_answers = live_answers  # answers can arrive while a step blocks (FlowRunner)
        self.interactions: dict[str, Interaction] = {}
        self.answers: dict[str, Any] = dict(answers or {})
        self._waiters: dict[str, threading.Event] = {}
        self._on_event = on_event
        self._event_lock = threading.RLock()
        self._lock = threading.RLock()
        self._seq = seq_start
        self._warned: set[str] = set()
        self._stopping = threading.Event()
        self._cancelled = threading.Event()
        self.cancel_reason: str | None = None
        # set by Flow.run / FlowRunner, used by sub-flows
        self.flow_path: str | None = None
        self.depth = 0  # nesting level of sub-flows
        self.store = None  # the RunStore of the runner, if any

    # --- state ---

    @property
    def stopping(self) -> bool:
        """True once the flow is stopping (aborted, cancelled, or a failure with fail_fast); long-running steps may check it"""
        return self._stopping.is_set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def cancel(self, reason: str = "cancelled"):
        """Cancel the run (callable from any thread): no new steps start, running steps should stop"""
        self.cancel_reason = reason
        self._cancelled.set()
        self._stopping.set()

    def abort(self, reason: str = "aborted"):
        raise FlowAborted(reason)

    # --- events ---

    @property
    def last_seq(self) -> int:
        return self._seq

    def emit(self, event_type: str, data: Any = None, step_id: str | None = None, attempt: int | None = None):
        """Emit an event. Events of a step get the "step." prefix ("log" -> "step.log")."""
        if step_id is not None and not event_type.startswith(("step.", "run.", "interaction.")):
            event_type = f"step.{event_type}"
        self._emit_event(event_type, data, step_id=step_id, attempt=attempt)

    def _emit(self, event: StepEvent):
        # kept for callers of the old API
        self.emit(event.type, event.data, step_id=event.step_id)

    def _emit_event(self, event_type: str, data: Any = None, step_id: str | None = None, attempt: int | None = None):
        with self._event_lock:
            self._seq += 1
            event = FlowEvent(
                seq=self._seq,
                ts=datetime.now(UTC),
                run_id=self.id,
                type=event_type,
                step_id=step_id,
                attempt=attempt,
                parent_run_id=self.parent_run_id,
                data=self.redactor.redact(data),
            )
            self.logger.debug("event %s %s [%s]: %s", event.seq, event.type, event.step_id, event.data)
            if self._on_event:
                try:
                    self._on_event(event)
                except Exception as e:
                    logger.warning("Event handler of flow '%s' failed: %s", self.flow_name, e)

    def warn(self, message: str, step_id: str | None = None):
        """Log a warning and emit it as a run.warning event (once per message)"""
        message = self.redactor.redact(message)
        with self._lock:
            if message in self._warned:
                return
            self._warned.add(message)
        logger.warning("Flow '%s': %s", self.flow_name, message)
        self._emit_event(ev.RUN_WARNING, {"message": message}, step_id=step_id)

    # --- env, secrets, services ---

    def declare(self, env: dict[str, str | None] | None = None, secrets: SecretDecls | None = None):
        """Add env and secret declarations (from a service definition); the flow's own declarations win"""
        with self._lock:
            for k, v in (env or {}).items():
                self.env_decls.setdefault(k, v)
            for k, v in (secrets or {}).items():
                self.secret_decls.setdefault(k, v)

    def get_env(self, name: str) -> str:
        """A declared env var: the process env value, else the flow's default. Others resolve to "" with a warning."""
        if name not in self.env_decls:
            self.warn(f"env '{name}' is not declared under env:; it resolves to an empty string")
            return ""
        value = self.process_env.get(name)
        if value is None:
            value = self.env_decls[name]
        if value is None:
            self.warn(f"env '{name}' is not set; it resolves to an empty string")
            return ""
        return value

    def env_values(self) -> dict[str, str]:
        """The declared env vars that have a value (merged into the env of command steps)"""
        result = {}
        for name, default in self.env_decls.items():
            value = self.process_env.get(name, default)
            if value is not None:
                result[name] = value
        return result

    def get_secret(self, name: str) -> str:
        spec = self.secret_decls.get(name)
        if spec is None:
            self.warn(f"secret '{name}' is not declared under secrets:; it resolves to an empty string")
            return ""
        value = get_secret_provider(spec.from_).get(name, spec, self.process_env)
        if value is None:
            self.warn(f"secret '{name}' is not set; it resolves to an empty string")
            return ""
        self.redactor.add(value)
        return value

    def service(self, service_id: str, cls: type[FlowService] | None = None) -> Any:
        """The opened service instance (opened on first use); cls checks its type"""
        return self.services.get(service_id, cls)

    # --- references ---

    def lookup(self, ref: str) -> Any:
        """Resolve a dotted reference like 'step0.stdout' or 'vars.name'"""
        head, *path = ref.strip().split(".")
        if head == "input":
            value = self.input
        elif head == "vars":
            value = self.vars
        elif head in ("env", "secrets", "services"):
            if not path:
                if head == "env":
                    return self.env_values()
                raise FlowError(f"Reference '${{{ref}}}' needs a name")
            name, *path = path
            if head == "env":
                value = self.get_env(name)
            elif head == "secrets":
                value = self.get_secret(name)
            else:
                value = self.services.values(name)
        elif head in self.results:
            value = self.results[head]
        elif head == "now":
            value = now_values() if path else now_values()["iso"]
        else:
            raise FlowError(f"Unknown reference '${{{ref}}}'")
        for part in path:
            value = _get_item(value, part, ref)
        return value

    def resolve(self, value: Any) -> Any:
        """Recursively resolve ${...} references in strings, dicts and lists"""
        return _resolve(value, self.lookup)

    def condition(self, expression: Any) -> bool:
        """Evaluate a condition (see geenii.flow.expr)"""
        return is_true(expression, self.lookup)

    # --- interactions ---

    def interact(
        self,
        interaction: Interaction,
        *,
        block: bool = False,
        step_id: str | None = None,
        attempt: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> Any:
        """
        Ask the user. Returns a stored answer (resumed run), else asks the live responder,
        else (block=True and the runner delivers answers live) waits for the answer,
        else raises FlowSuspended, which suspends the run.
        """
        iid = interaction.id
        with self._lock:
            if iid in self.answers:
                return self.answers[iid]
            if step_id is not None and interaction.step_id is None:
                interaction = interaction.model_copy(update={"step_id": step_id})
            self.interactions[iid] = interaction
        self._emit_event(
            ev.INTERACTION_REQUESTED,
            interaction.model_dump(mode="json", fallback=str),
            step_id=step_id,
            attempt=attempt,
        )
        if self.responder is not None:
            answer = validate_answer(interaction, self.responder(interaction))
            self._record_answer(interaction, answer, attempt)
            return answer
        if block and self.live_answers:
            return self._wait_for_answer(interaction, should_stop or (lambda: self.stopping))
        raise FlowSuspended(interaction)

    def _wait_for_answer(self, interaction: Interaction, should_stop: Callable[[], bool]) -> Any:
        iid = interaction.id
        with self._lock:
            waiter = self._waiters.setdefault(iid, threading.Event())
        deadline = time.monotonic() + interaction.timeout if interaction.timeout else None
        try:
            while not waiter.wait(0.1):
                if should_stop():
                    raise FlowCancelled(f"Stopped while waiting for interaction '{iid}'")
                if deadline is not None and time.monotonic() >= deadline:
                    if interaction.default is not None:
                        self._record_answer(interaction, interaction.default, None)
                        return interaction.default
                    raise TimeoutError(f"Interaction '{iid}' was not answered within {interaction.timeout}s")
        finally:
            with self._lock:
                self._waiters.pop(iid, None)
        return self.answers[iid]

    def deliver_answer(self, interaction_id: str, answer: Any) -> bool:
        """
        Answer an interaction of the running run (from another thread). Returns True if a step was
        waiting for it. Raises KeyError for an unknown interaction and InvalidAnswer for a bad answer.
        """
        with self._lock:
            interaction = self.interactions.get(interaction_id)
            if interaction is None:
                raise KeyError(interaction_id)
            waiter = self._waiters.get(interaction_id)
        answer = validate_answer(interaction, answer)
        self._record_answer(interaction, answer, None)
        if waiter is not None:
            waiter.set()
            return True
        return False

    def _record_answer(self, interaction: Interaction, answer: Any, attempt: int | None):
        if interaction.secret:
            self.redactor.add(answer if isinstance(answer, str) else json.dumps(answer, default=str))
        with self._lock:
            self.answers[interaction.id] = answer
        self._emit_event(
            ev.INTERACTION_ANSWERED,
            {"id": interaction.id, "answer": MASK if interaction.secret else answer},
            step_id=interaction.step_id,
            attempt=attempt,
        )

    def pending_interactions(self) -> list[Interaction]:
        with self._lock:
            return [i for i in self.interactions.values() if i.id not in self.answers]


class StepContext:
    """
    The context a processor gets: the FlowContext plus the step's id, attempt and cancel flag.
    Everything else is delegated to the FlowContext.
    """

    def __init__(self, ctx: FlowContext, step_id: str, attempt: int = 1, loop: dict | None = None):
        self.flow = ctx
        self.step_id = step_id
        self.attempt = attempt
        self.loop = loop  # {"item", "index", "count"} for an iteration of a foreach step
        self._cancel = threading.Event()
        self.timed_out = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.flow, name)

    @property
    def key(self) -> str:
        """The step id, with the item index in a foreach iteration ("step[2]"); used for interaction and run ids"""
        return self.step_id if self.loop is None else f"{self.step_id}[{self.loop['index']}]"

    def for_item(self, index: int, item: Any, count: int) -> "StepContext":
        """The context of one iteration of a foreach step (shares the cancel flag)"""
        sub = StepContext(self.flow, self.step_id, self.attempt, {"item": item, "index": index, "count": count})
        sub._cancel = self._cancel
        sub._timed_out = self._timed_out
        return sub

    @property
    def timed_out(self) -> bool:
        return self._timed_out[0]

    @timed_out.setter
    def timed_out(self, value: bool):
        if not hasattr(self, "_timed_out"):
            self._timed_out = [False]
        self._timed_out[0] = value

    def lookup(self, ref: str) -> Any:
        head, *path = ref.strip().split(".")
        if head != "foreach":
            return self.flow.lookup(ref)
        if self.loop is None:
            raise FlowError(f"Reference '${{{ref}}}' is only available in a step with foreach")
        value: Any = self.loop
        for part in path:
            value = _get_item(value, part, ref)
        return value

    def resolve(self, value: Any) -> Any:
        return _resolve(value, self.lookup)

    def condition(self, expression: Any) -> bool:
        return is_true(expression, self.lookup)

    @property
    def stopping(self) -> bool:
        """True once the flow is stopping or this step was cancelled (timeout)"""
        return self.flow.stopping or self._cancel.is_set()

    def cancel_step(self, timed_out: bool = False):
        if timed_out:
            self.timed_out = True
        self._cancel.set()

    def emit(self, event_type: str, data: Any = None, step_id: str | None = None):
        self.flow.emit(event_type, data, step_id=step_id or self.step_id, attempt=self.attempt)

    def _emit(self, event: StepEvent):
        self.emit(event.type, event.data, step_id=event.step_id)

    def warn(self, message: str):
        self.flow.warn(message, step_id=self.step_id)

    def interact(self, interaction: Interaction | None = None, *, block: bool = False, **kwargs: Any) -> Any:
        """
        Ask the user: ctx.interact(Interaction(...)) or ctx.interact(kind="approve", prompt="...", id="key").
        An id without ":" is prefixed with the step id ("<step_id>:<key>"; default key "answer").
        """
        if interaction is None:
            kwargs.setdefault("id", "answer")
            interaction = Interaction(**kwargs)
        if ":" not in interaction.id:
            interaction = interaction.model_copy(update={"id": f"{self.key}:{interaction.id}"})
        return self.flow.interact(
            interaction,
            block=block,
            step_id=self.step_id,
            attempt=self.attempt,
            should_stop=lambda: self.stopping,
        )


_REF = re.compile(r"\$?\$\{([^}]+)\}")
_REF_FULL = re.compile(r"\$\{([^}]+)\}")


def _config_references(value: Any) -> set[str]:
    """The ${...} references (without the braces) in strings inside value; $${...} escapes are skipped"""
    if isinstance(value, str):
        return {m.group(1) for m in _REF.finditer(value) if not m.group(0).startswith("$$")}
    if isinstance(value, dict):
        return set().union(*(_config_references(v) for v in value.values()))
    if isinstance(value, (list, tuple)):
        return set().union(*(_config_references(v) for v in value))
    return set()


def _resolve(value: Any, lookup: Callable[[str], Any]) -> Any:
    """Recursively resolve ${...} references in strings, dicts and lists"""
    if isinstance(value, str):
        m = _REF_FULL.fullmatch(value)
        if m:
            return lookup(m.group(1))

        def repl(m: re.Match) -> str:
            if m.group(0).startswith("$$"):
                return m.group(0)[1:]
            v = lookup(m.group(1))
            return v if isinstance(v, str) else json.dumps(v, default=str)

        return _REF.sub(repl, value)
    if isinstance(value, dict):
        return {k: _resolve(v, lookup) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_resolve(v, lookup) for v in value)
    return value


def _has_reference(value: Any) -> bool:
    return bool(_config_references(value))


def _get_item(value: Any, key: str, ref: str) -> Any:
    try:
        if isinstance(value, dict):
            return value[key]
        if isinstance(value, (list, tuple)):
            return value[int(key)]
        return getattr(value, key)
    except KeyError, IndexError, ValueError, AttributeError:
        raise FlowError(f"Cannot resolve '{key}' in reference '${{{ref}}}'") from None


# --- processors ---


class FlowProcessor:
    """
    Base class for processing steps.

    Subclasses implement process() as a generator: yield StepEvents (or any
    value, which is wrapped as a "data" event) while working, and return the
    step output. A plain (non-generator) process() returning the output works too.
    The ctx passed to process() is a StepContext.
    """

    type_name: ClassVar[str | None] = None
    config_model: ClassVar[type[pydantic.BaseModel] | None] = None
    output_model: ClassVar[type[pydantic.BaseModel] | None] = None
    # metadata for routes and UIs
    title: ClassVar[str | None] = None
    category: ClassVar[str | None] = None
    icon: ClassVar[str | None] = None

    def __init__(self, config: dict | None = None):
        config = config or {}
        self.config = self.config_model.model_validate(config) if self.config_model else config

    def __str__(self) -> str:
        return f"{self.__class__.__name__}({self.config})"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, Any]:
        raise NotImplementedError
        yield  # pragma: no cover

    @classmethod
    def describe(cls) -> dict:
        """Name, docs and the JSON schemas of the config and output"""
        doc = inspect.cleandoc(cls.__doc__ or "")
        name = cls.type_name or f"{cls.__module__}:{cls.__name__}"
        return {
            "name": name,
            "title": cls.title or name.replace("_", " ").capitalize(),
            "description": doc,
            "category": cls.category,
            "icon": cls.icon,
            "aliases": sorted(a for a, n in _PROCESSOR_ALIASES.items() if n == cls.type_name),
            "config_schema": cls.config_model.model_json_schema() if cls.config_model else None,
            "output_schema": cls.output_model.model_json_schema() if cls.output_model else None,
        }


_PROCESSOR_REGISTRY: dict[str, type[FlowProcessor]] = {}
# deprecated names -> current names
_PROCESSOR_ALIASES: dict[str, str] = {}


def register_processor(name: str, aliases: Iterable[str] = ()):
    """Class decorator registering a processor type under a short name (and deprecated aliases)"""

    def decorator(cls: type[FlowProcessor]) -> type[FlowProcessor]:
        cls.type_name = name
        _PROCESSOR_REGISTRY[name] = cls
        for alias in aliases:
            _PROCESSOR_ALIASES[alias] = name
        return cls

    return decorator


def _import_builtin_processors():
    import geenii.flow.processor  # noqa: F401 - registers the built-in processors


def list_processor_types() -> dict[str, type[FlowProcessor]]:
    """All registered processor types by name, including the built-in processors (not the aliases)"""
    _import_builtin_processors()
    return dict(sorted(_PROCESSOR_REGISTRY.items()))


def processor_alias(processor: str) -> str | None:
    """The current name if processor is a deprecated alias"""
    _import_builtin_processors()
    return _PROCESSOR_ALIASES.get(processor)


def get_step_processor_class(processor: str) -> type[FlowProcessor]:
    if ":" in processor:
        module_name, class_name = processor.split(":", 1)
        cls = getattr(importlib.import_module(module_name), class_name, None)
        if cls is None:
            raise FlowError(f"Processor class '{class_name}' not found in '{module_name}'")
    else:
        _import_builtin_processors()
        cls = _PROCESSOR_REGISTRY.get(_PROCESSOR_ALIASES.get(processor, processor))
        if cls is None:
            raise FlowError(f"Unknown processor type '{processor}'")
    if not (inspect.isclass(cls) and issubclass(cls, FlowProcessor)):
        raise FlowError(f"'{processor}' is not a FlowProcessor")
    return cls


# --- flow ---


class _ScheduledStep:
    """A step submitted to the executor"""

    __slots__ = ("spec", "pause", "ctx")

    def __init__(self, spec: FlowStepSpec, pause: bool, ctx: "StepContext"):
        self.spec = spec
        self.pause = pause
        self.ctx = ctx


class Flow:
    """
    Assembles the steps to a workflow
    """

    def __init__(
        self,
        name: str,
        steps: list[FlowStepSpec | dict] | None = None,
        edges: list[FlowEdge | dict | tuple[str, str]] | None = None,
        variables: dict | None = None,
        max_workers: int = 1,
        *,
        description: str | None = None,
        version: str | None = None,
        inputs: dict | None = None,
        output: Any = None,
        env: dict | None = None,
        secrets: dict | None = None,
        services: dict | None = None,
        policy: FlowPolicy | dict | None = None,
        fail_fast: bool = False,
        layout: Any = None,
        triggers: list[TriggerSpec | dict] | None = None,
    ):
        self.name = name
        self.description = description
        self.version = version
        self.inputs = inputs
        self.output = output
        self.steps: list[FlowStepSpec] = []
        self._edges: list[FlowEdge] = []
        self.variables = dict(variables or {})
        self.env: dict[str, str | None] = parse_env_decls(env)
        self.secrets: SecretDecls = parse_secret_decls(
            {
                k: v.model_dump(by_alias=True) if isinstance(v, pydantic.BaseModel) else v
                for k, v in (secrets or {}).items()
            }
        )
        self.services: dict[str, ServiceSpec] = {
            k: v if isinstance(v, ServiceSpec) else ServiceSpec.model_validate(v or {})
            for k, v in (services or {}).items()
        }
        self.policy = FlowPolicy.model_validate(policy) if isinstance(policy, dict) else policy
        # number of steps that may run at the same time; 1 runs them sequentially in the calling thread
        self.max_workers = max_workers
        # True: a failed step stops the whole flow; False: only its descendants are skipped
        self.fail_fast = fail_fast
        self.layout = layout
        self.triggers: list[TriggerSpec] = [
            t if isinstance(t, TriggerSpec) else TriggerSpec.model_validate(t) for t in triggers or []
        ]
        for step in steps or []:
            self.add_step(step)
        for edge in edges or []:
            self.add_edge(edge)

    def add_step(self, step: FlowStepSpec | dict) -> FlowStepSpec:
        if isinstance(step, dict):
            step = FlowStepSpec.model_validate(step)
        if step.id in RESERVED_IDS:
            raise FlowError(f"Step id '{step.id}' is reserved")
        if any(s.id == step.id for s in self.steps):
            raise FlowError(f"Duplicate step id '{step.id}'")
        self.steps.append(step)
        return step

    def get_step(self, step_id: str) -> FlowStepSpec | None:
        return next((s for s in self.steps if s.id == step_id), None)

    def add_edge(self, edge: FlowEdge | dict | tuple[str, str] | str, to_step: str | None = None) -> FlowEdge:
        """Add an edge: add_edge("a", "b"), add_edge(("a", "b")) or add_edge(FlowEdge(...))"""
        if isinstance(edge, str):
            edge = FlowEdge(from_step=edge, to_step=to_step)
        elif isinstance(edge, (tuple, list)):
            edge = FlowEdge(from_step=edge[0], to_step=edge[1])
        elif isinstance(edge, dict):
            edge = FlowEdge.model_validate(edge)
        if edge.from_step == edge.to_step:
            raise FlowError(f"Step '{edge.from_step}' cannot run after itself")
        if edge not in self._edges:
            self._edges.append(edge)
        return edge

    @property
    def edges(self) -> list[FlowEdge]:
        """
        All edges: explicit ones plus those inferred from each step's `depends_on`.
        A step without edges is an independent root.
        """
        edges = list(self._edges)
        for step in self.steps:
            for dep in step.depends_on:
                edge = FlowEdge(from_step=dep, to_step=step.id)
                if edge not in edges:
                    edges.append(edge)
        return edges

    def predecessors(self) -> dict[str, list[str]]:
        """Map of step id -> ids of the steps it runs after (in edge order)"""
        ids = {s.id for s in self.steps}
        preds: dict[str, list[str]] = {s.id: [] for s in self.steps}
        for e in self.edges:
            for step_id in (e.from_step, e.to_step):
                if step_id not in ids:
                    raise FlowError(f"Edge {e.from_step} -> {e.to_step}: unknown step '{step_id}'")
            preds[e.to_step].append(e.from_step)
        return preds

    def successors(self) -> dict[str, list[str]]:
        succ: dict[str, list[str]] = {s.id: [] for s in self.steps}
        for step_id, preds in self.predecessors().items():
            for p in preds:
                succ[p].append(step_id)
        return succ

    def leaves(self) -> list[str]:
        """Ids of the steps no other step runs after"""
        return [step_id for step_id, succ in self.successors().items() if not succ]

    def ancestors(self) -> dict[str, set[str]]:
        """Map of step id -> ids of all steps it runs after, directly or indirectly"""
        preds = self.predecessors()
        result: dict[str, set[str]] = {}
        for step_id in preds:
            seen: set[str] = set()
            todo = list(preds[step_id])
            while todo:
                p = todo.pop()
                if p not in seen:
                    seen.add(p)
                    todo.extend(preds[p])
            result[step_id] = seen
        return result

    def check_references(self) -> list[str]:
        """
        Warnings for ${...} references in step configs that may not resolve: a reference
        to a step the referencing step doesn't depend on (directly or indirectly), to
        the step itself, to an unknown name, or to an undeclared env var or secret.
        Raises FlowError if an edge references an unknown step.
        """
        return [d.message for d in self._reference_diagnostics()]

    def _reference_diagnostics(self) -> list[Diagnostic]:
        ancestors = self.ancestors()
        result = []
        for i, step in enumerate(self.steps):
            refs = _config_references(step.config) | _config_references(step.when) | _config_references(step.foreach)
            for ref in sorted(refs):
                head, *rest = ref.strip().split(".")
                name = rest[0] if rest else None
                if head == "env":
                    problem = f"env '{name}' is not declared under env:" if name and name not in self.env else None
                elif head == "secrets":
                    problem = (
                        f"secret '{name}' is not declared under secrets:" if name and name not in self.secrets else None
                    )
                elif head == "foreach" and step.foreach is None:
                    problem = "only available in a step with foreach"
                elif head in RESERVED_IDS or head in ancestors[step.id]:
                    problem = None
                elif head in SOFT_REFERENCE_ROOTS and head not in ancestors:
                    problem = None
                elif head == step.id:
                    problem = "references itself"
                elif head in ancestors:
                    problem = f"doesn't depend on '{head}'; add it to depends_on"
                else:
                    problem = f"unknown step '{head}'"
                if problem:
                    result.append(
                        Diagnostic(
                            severity="warning",
                            message=f"Step '{step.id}': reference '${{{ref}}}': {problem}",
                            step_id=step.id,
                            path=f"steps.{i}.config",
                        )
                    )
        return result

    def execution_order(self) -> list[FlowStepSpec]:
        """Topological order of the steps; ties keep insertion order. Raises FlowError on cycles."""
        preds = self.predecessors()
        done: set[str] = set()
        order: list[FlowStepSpec] = []
        remaining = list(self.steps)
        while remaining:
            ready = next((s for s in remaining if all(p in done for p in preds[s.id])), None)
            if ready is None:
                raise FlowError(f"Cycle between steps: {', '.join(s.id for s in remaining)}")
            remaining.remove(ready)
            done.add(ready.id)
            order.append(ready)
        return order

    @staticmethod
    def step_service_ids(step: FlowStepSpec) -> list[str]:
        """The services a step uses: its config's `service` and ${services.<id>...} references"""
        ids = set()
        service = step.config.get("service")
        if isinstance(service, str) and not _has_reference(service):
            ids.add(service)
        for ref in _config_references(step.config):
            parts = ref.strip().split(".")
            if parts[0] == "services" and len(parts) > 1:
                ids.add(parts[1])
        return sorted(ids)

    def validate(self, shared_services: dict[str, ServiceSpec] | None = None) -> list[Diagnostic]:
        """
        Check the flow without running it: the graph, processor types and configs, references,
        services and the tool policy. Returns diagnostics (errors and warnings).
        shared_services: the shared service definitions (default: loaded from the service dirs).
        """
        from geenii.flow.service.base import get_service_class, load_shared_services

        diags: list[Diagnostic] = []
        graph_ok = True
        try:
            self.execution_order()
        except FlowError as e:
            graph_ok = False
            diags.append(Diagnostic(severity="error", message=str(e), path="edges"))

        for i, step in enumerate(self.steps):
            path = f"steps.{i}"
            try:
                cls = get_step_processor_class(step.processor)
            except (FlowError, ImportError) as e:
                diags.append(
                    Diagnostic(
                        severity="error", message=f"Step '{step.id}': {e}", step_id=step.id, path=f"{path}.processor"
                    )
                )
                continue
            if step.when is not None:
                try:
                    check_expression(step.when)
                except ExpressionError as e:
                    diags.append(
                        Diagnostic(
                            severity="error",
                            message=f"Step '{step.id}': when: {e}",
                            step_id=step.id,
                            path=f"{path}.when",
                        )
                    )
            if (
                step.foreach is not None
                and not isinstance(step.foreach, (list, dict))
                and not (isinstance(step.foreach, str) and _REF_FULL.fullmatch(step.foreach.strip()))
            ):
                diags.append(
                    Diagnostic(
                        severity="error",
                        message=f"Step '{step.id}': foreach must be a list or a single ${{...}} reference",
                        step_id=step.id,
                        path=f"{path}.foreach",
                    )
                )
            alias = processor_alias(step.processor)
            if alias:
                diags.append(
                    Diagnostic(
                        severity="warning",
                        message=f"Step '{step.id}': processor '{step.processor}' is deprecated, use '{alias}'",
                        step_id=step.id,
                        path=f"{path}.processor",
                    )
                )
            if cls.config_model:
                diags.extend(
                    _config_diagnostics(cls.config_model, step.config, f"Step '{step.id}'", f"{path}.config", step.id)
                )

        if graph_ok:
            diags.extend(self._reference_diagnostics())

        shared = load_shared_services() if shared_services is None else shared_services
        for service_id, spec in self.services.items():
            merged = spec.merged_over(shared[service_id]) if service_id in shared else spec
            path = f"services.{service_id}"
            if not merged.type:
                diags.append(
                    Diagnostic(
                        severity="error",
                        message=f"Service '{service_id}' has no type and no shared definition",
                        path=path,
                    )
                )
                continue
            try:
                service_cls = get_service_class(merged.type)
            except (FlowError, ImportError) as e:
                diags.append(Diagnostic(severity="error", message=f"Service '{service_id}': {e}", path=f"{path}.type"))
                continue
            if service_cls.config_model:
                diags.extend(
                    _config_diagnostics(
                        service_cls.config_model, merged.config, f"Service '{service_id}'", f"{path}.config"
                    )
                )
        for i, step in enumerate(self.steps):
            for service_id in self.step_service_ids(step):
                if service_id not in self.services and service_id not in shared:
                    diags.append(
                        Diagnostic(
                            severity="error",
                            message=f"Step '{step.id}': unknown service '{service_id}'",
                            step_id=step.id,
                            path=f"steps.{i}.config",
                        )
                    )

        for i, trigger in enumerate(self.triggers):
            if trigger.secret and trigger.secret not in self.secrets:
                diags.append(
                    Diagnostic(
                        severity="error",
                        message=f"Trigger '{trigger.name(i)}': secret '{trigger.secret}' is not declared under secrets:",
                        path=f"triggers.{i}.secret",
                    )
                )
            if trigger.webhook and not trigger.secret:
                diags.append(
                    Diagnostic(
                        severity="warning",
                        message=f"Trigger '{trigger.name(i)}': a webhook without a secret can be called by anyone "
                        "who can reach the API",
                        path=f"triggers.{i}",
                    )
                )
        if self.policy and self.policy.tools.ask:
            diags.append(
                Diagnostic(
                    severity="warning",
                    message=f"The tool policy asks for approval ({', '.join(self.policy.tools.ask)}); "
                    "the flow can't run unattended",
                    path="policy.tools.ask",
                )
            )
        for i, step in enumerate(self.steps):
            if step.pause_before:
                diags.append(
                    Diagnostic(
                        severity="warning",
                        message=f"Step '{step.id}' pauses before it runs (pause_before)",
                        step_id=step.id,
                        path=f"steps.{i}.pause_before",
                    )
                )
        return diags

    def version_hash(self) -> str:
        """A hash of the definition (without `layout`), to detect changes between runs"""
        data = self.to_dict()
        data.pop("layout", None)
        return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def to_mermaid(self, direction: str = "LR") -> str:
        """
        The flow graph as a Mermaid flowchart. Nodes show the step id and type.
        Raises FlowError if an edge references an unknown step; cycles are drawn as they are.
        """
        self.predecessors()  # validates the edges
        node = {s.id: f"n{i}" for i, s in enumerate(self.steps)}

        def label(text: str) -> str:
            return text.replace('"', "#quot;")

        lines = [f"flowchart {direction}"]
        for s in self.steps:
            lines.append(f'    {node[s.id]}["{label(s.id)}<br/>({label(s.processor)})"]')
        for e in self.edges:
            lines.append(f"    {node[e.from_step]} --> {node[e.to_step]}")
        return "\n".join(lines) + "\n"

    def to_dot(self, direction: str = "LR") -> str:
        """
        The flow graph in Graphviz DOT format. Nodes show the step id and type.
        Raises FlowError if an edge references an unknown step; cycles are drawn as they are.
        """
        self.predecessors()  # validates the edges

        def esc(text: str) -> str:
            return text.replace("\\", "\\\\").replace('"', '\\"')

        def quote(text: str) -> str:
            return f'"{esc(text)}"'

        lines = [
            f"digraph {quote(self.name)} {{",
            f"    rankdir={direction};",
            '    node [shape=box, style=rounded, fontname="Helvetica"];',
        ]
        for s in self.steps:
            lines.append(f'    {quote(s.id)} [label="{esc(s.id)}\\n{esc(s.processor)}"];')
        for e in self.edges:
            lines.append(f"    {quote(e.from_step)} -> {quote(e.to_step)};")
        lines.append("}")
        return "\n".join(lines) + "\n"

    @classmethod
    def from_dict(cls, data: dict, default_name: str | None = None) -> "Flow":
        """
        Build a flow from its definition. Unknown keys are errors. default_name is used
        when the definition has no name (from_file passes the file name).
        Raises FlowDefinitionError (a FlowError) with diagnostics.
        """
        if not isinstance(data, dict):
            raise FlowDefinitionError("A flow definition must be a mapping")
        try:
            d = FlowDefinition.model_validate(data)
        except pydantic.ValidationError as e:
            diags = diagnostics_from_validation_error(e)
            raise FlowDefinitionError("; ".join(x.message for x in diags), diags) from None
        name = d.name or default_name
        if not name:
            diag = Diagnostic(severity="error", message="The flow has no name", path="name")
            raise FlowDefinitionError(diag.message, [diag])
        try:
            return cls(
                name=name,
                steps=d.steps,
                edges=d.edges,
                variables=d.vars,
                max_workers=d.max_workers,
                description=d.description,
                version=d.version,
                inputs=d.inputs,
                output=d.output,
                env=d.env,
                secrets=d.secrets,
                services=d.services,
                policy=d.policy,
                fail_fast=d.fail_fast,
                layout=d.layout,
                triggers=d.triggers,
            )
        except FlowError as e:
            raise FlowDefinitionError(str(e), [Diagnostic(severity="error", message=str(e), path="steps")]) from None

    @staticmethod
    def parse_text(text: str, fmt: str) -> Any:
        """Parse flow file text; fmt is "yaml", "json" or "toml"."""
        if fmt == "toml":
            try:
                return tomllib.loads(text)
            except tomllib.TOMLDecodeError as e:
                raise FlowDefinitionError(f"Invalid TOML: {e}") from None
        if fmt == "json":
            try:
                return json.loads(text)
            except json.JSONDecodeError as e:
                raise FlowDefinitionError(f"Invalid JSON: {e}") from None
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise FlowDefinitionError(f"Invalid YAML: {e}") from None

    @staticmethod
    def file_format(path: str | Path) -> str:
        suffix = Path(path).suffix.lower()
        if suffix == ".toml":
            return "toml"
        if suffix == ".json":
            return "json"
        if suffix in YAML_SUFFIXES:
            return "yaml"
        raise FlowError(f"Unsupported flow file type '{suffix}'")

    @classmethod
    def from_file(cls, path: str | Path) -> "Flow":
        """Load a flow from a .yaml/.yml, .json or .toml file. A flow without a name gets the file name."""
        path = Path(path)
        fmt = cls.file_format(path)
        return cls.from_dict(cls.parse_text(path.read_text(), fmt), default_name=path.stem)

    def to_dict(self) -> dict:
        """
        The flow definition in the structure from_dict() reads. Fields with default
        values are left out; edges are the explicit ones (not those from `depends_on`).
        """
        data: dict[str, Any] = {"name": self.name}
        if self.description:
            data["description"] = self.description
        if self.version:
            data["version"] = self.version
        if self.inputs:
            data["inputs"] = self.inputs
        data["max_workers"] = self.max_workers
        if self.fail_fast:
            data["fail_fast"] = True
        if self.variables:
            data["vars"] = self.variables
        if self.env:
            data["env"] = dict(self.env)
        if self.secrets:
            data["secrets"] = {k: v.model_dump(by_alias=True, exclude_defaults=True) for k, v in self.secrets.items()}
        if self.services:
            data["services"] = {k: v.model_dump(by_alias=True, exclude_defaults=True) for k, v in self.services.items()}
        if self.policy is not None:
            data["policy"] = self.policy.model_dump(exclude_defaults=True)
        if self.output is not None:
            data["output"] = self.output
        if self._edges:
            data["edges"] = [e.model_dump() for e in self._edges]
        data["steps"] = [s.model_dump(exclude_defaults=True) for s in self.steps]
        if self.triggers:
            data["triggers"] = [t.model_dump(exclude_defaults=True) for t in self.triggers]
        if self.layout is not None:
            data["layout"] = self.layout
        return data

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def to_file(self, path: str | Path):
        """Write the flow definition to a .yaml/.yml, .json or .toml file, readable with from_file()"""
        path = Path(path)
        fmt = self.file_format(path)
        if fmt == "toml":
            text = tomli_w.dumps(self.to_dict())
        elif fmt == "json":
            text = self.to_json() + "\n"
        else:
            text = yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True)
        path.write_text(text)

    # --- running ---

    def run(
        self,
        input_data: Any = None,
        on_event: Callable[[FlowEvent], None] | None = None,
        max_workers: int | None = None,
        snapshot: str | Path | Callable[[FlowSnapshot], None] | None = None,
        context_id: str | None = None,
        *,
        env: dict[str, str] | None = None,
        responder: Responder | None = None,
        breakpoints: Iterable[str] = (),
        resume: FlowSnapshot | None = None,
        rerun_failed: bool = True,
        answers: dict[str, Any] | None = None,
        live_answers: bool = False,
        on_start: Callable[[FlowContext], None] | None = None,
        owner: str | None = None,
        shared_services: dict[str, ServiceSpec] | None = None,
        parent_run_id: str | None = None,
        seq_start: int = 0,
        resume_reason: Any = None,
        flow_path: str | None = None,
        depth: int = 0,
        trigger: dict | None = None,
    ) -> FlowResult:
        """
        Run the flow. max_workers overrides Flow.max_workers for this run.
        context_id identifies the run (FlowContext.id); a random id is generated if not given.
        snapshot is a file path or a callback that gets a FlowSnapshot when the run starts,
        after steps finish and when the run ends (from the runner thread). Errors while
        saving a snapshot are logged and don't stop the flow.

        env: overrides of the process env (for ${env.*}, secrets and command steps).
        responder: answers interactions right away (e.g. a terminal prompt); without one, an
        interaction suspends the run (status "waiting").
        breakpoints: step ids that pause before they run (like pause_before).
        resume: a snapshot of an earlier run of this flow to continue: its successful steps (and failed
        ones, unless rerun_failed) are kept, the others run. Its answers are replayed.
        answers: answers to interactions (added to the resumed ones).
        live_answers: a step may block waiting for an answer delivered with ctx.deliver_answer().
        on_start: called with the FlowContext before the first step (to cancel or answer from outside).
        depth: nesting level (sub-flows).
        trigger: what started the run (recorded in the snapshot and run.started).

        Raises FlowError for an invalid graph (unknown step in an edge, cycle) or max_workers < 1.
        """
        workers = self.max_workers if max_workers is None else max_workers
        if workers < 1:
            raise FlowError(f"max_workers must be at least 1, got {workers}")
        order = self.execution_order()
        preds = self.predecessors()
        spec_by_id = {s.id: s for s in self.steps}
        breakpoints = set(breakpoints) | (set(resume.breakpoints) if resume else set())
        for step_id in breakpoints:
            if step_id not in spec_by_id:
                raise FlowError(f"Breakpoint at unknown step '{step_id}'")

        env_overrides = dict(env or {})
        run_vars = dict(self.variables)
        replay_answers: dict[str, Any] = {}
        attempts: dict[str, int] = {}
        if resume is not None:
            run_vars.update(resume.vars)
            secret_ids = {i.id for i in resume.interactions if i.secret}
            replay_answers = {k: v for k, v in resume.answers.items() if k not in secret_ids or v != MASK}
            attempts = dict(resume.attempts)
            context_id = context_id or resume.context_id
            input_data = resume.input if input_data is None else input_data
            parent_run_id = parent_run_id or resume.parent_run_id
            owner = owner or resume.owner
            flow_path = flow_path or resume.flow_path
            trigger = trigger or resume.trigger
        replay_answers.update(answers or {})

        ctx = FlowContext(
            self.name,
            input_data=input_data,
            variables=run_vars,
            on_event=on_event,
            context_id=context_id,
            env_decls=self.env,
            process_env={**os.environ, **env_overrides},
            secret_decls=self.secrets,
            services=self.services,
            shared_services=shared_services,
            responder=responder,
            answers=replay_answers,
            live_answers=live_answers,
            policy=self.policy,
            parent_run_id=parent_run_id,
            seq_start=seq_start,
        )
        ctx.flow_path = flow_path
        ctx.depth = depth
        if resume is not None:
            ctx.interactions = {i.id: i for i in resume.interactions}
        for iid, answer in replay_answers.items():
            interaction = ctx.interactions.get(iid)
            if interaction is not None and interaction.secret:
                ctx.redactor.add(answer if isinstance(answer, str) else json.dumps(answer, default=str))

        results: dict[str, StepResult] = {}
        # outputs of finished steps; a failed step with on_error="continue" contributes None
        outputs: dict[str, Any] = {}
        if resume is not None:
            for r in resume.steps:
                if r.step_id in spec_by_id and (r.status == "success" or (r.status == "failed" and not rerun_failed)):
                    results[r.step_id] = r
                    outputs[r.step_id] = r.output
                    if r.status == "success":
                        ctx.results[r.step_id] = r.output
        pending = [s for s in order if s.id not in results]
        running: dict[Future, _ScheduledStep] = {}
        starting: list[_ScheduledStep] = []  # about to be submitted (shown as running in snapshots)
        flow_dict = self.to_dict()
        flow_version = self.version_hash()
        started_at = resume.started_at if resume is not None else datetime.now(UTC)
        state: dict[str, Any] = {"error": None, "output": None}

        def redacted_result(r: StepResult) -> StepResult:
            return StepResult.model_validate(ctx.redactor.redact(r.model_dump())) if ctx.redactor else r

        def save_snapshot(snapshot_status: str):
            if snapshot is None:
                return
            now = datetime.now(UTC)
            redact = ctx.redactor.redact
            snap = FlowSnapshot(
                context_id=ctx.id,
                flow=flow_dict,
                input=redact(input_data),
                status=snapshot_status,
                started_at=started_at,
                updated_at=now,
                finished_at=now if snapshot_status in FINISHED_RUN_STATUSES else None,
                steps=[redacted_result(results[s.id]) for s in order if s.id in results],
                running=[r.spec.id for r in [*running.values(), *starting]],
                pending=[s.id for s in pending],
                flow_name=self.name,
                flow_version=flow_version,
                flow_path=flow_path,
                owner=owner,
                parent_run_id=parent_run_id,
                vars=redact(run_vars),
                env={k: redact(v) for k, v in ctx.env_values().items()},
                env_overrides={k: redact(v) for k, v in env_overrides.items()},
                breakpoints=sorted(breakpoints),
                interactions=list(ctx.interactions.values()),
                answers={
                    k: MASK if (i := ctx.interactions.get(k)) is not None and i.secret else redact(v)
                    for k, v in ctx.answers.items()
                },
                attempts=dict(attempts),
                output=redact(state["output"]),
                error=state["error"],
                pid=os.getpid(),
                trigger=trigger,
            )
            try:
                snapshot(snap) if callable(snapshot) else snap.save(snapshot)
            except Exception as e:
                logger.warning("Cannot save snapshot of flow '%s': %s", self.name, e)

        if on_start is not None:
            on_start(ctx)

        if resume is None:
            ctx._emit_event(
                ev.RUN_STARTED,
                {
                    "flow": self.name,
                    "flow_version": flow_version,
                    "input": truncate(input_data) if _jsonable(input_data) else str(input_data),
                    "breakpoints": sorted(breakpoints),
                    "trigger": trigger,
                },
            )
        else:
            ctx._emit_event(
                ev.RUN_RESUMED,
                {"reason": resume_reason, "kept": sorted(results), "rerun": [s.id for s in pending]},
            )
        status = "failed"
        try:
            for diag in self._reference_diagnostics():
                ctx.warn(diag.message, step_id=diag.step_id)
            for spec in self.steps:
                alias = processor_alias(spec.processor)
                if alias:
                    ctx.warn(f"Step '{spec.id}': processor '{spec.processor}' is deprecated, use '{alias}'", spec.id)

            if self.inputs and resume is None:
                try:
                    jsonschema.validate(input_data, self.inputs)
                except jsonschema.ValidationError as e:
                    state["error"] = f"Invalid input: {e.message}"
                except jsonschema.SchemaError as e:
                    state["error"] = f"Invalid inputs schema: {e.message}"
            if state["error"]:
                for spec in pending:
                    results[spec.id] = StepResult(step_id=spec.id, status="skipped", cause=state["error"])
                    ctx._emit_event(ev.STEP_SKIPPED, {"cause": state["error"]}, step_id=spec.id)
                pending.clear()

            save_snapshot("running")
            status = self._schedule(
                ctx,
                order,
                preds,
                spec_by_id,
                pending,
                running,
                starting,
                results,
                outputs,
                attempts,
                breakpoints,
                workers,
                save_snapshot,
            )
            if state["error"]:
                status = "failed"
            if ctx.cancelled:
                status = "cancelled"
            elif any(r.status == "waiting" for r in results.values()):
                status = "waiting"
            if status != "waiting":
                cause = "run cancelled" if ctx.cancelled else "run stopped"
                for spec in list(pending):
                    results[spec.id] = StepResult(step_id=spec.id, status="skipped", cause=cause)
                    pending.remove(spec)
                    ctx._emit_event(ev.STEP_SKIPPED, {"cause": cause}, step_id=spec.id)
                state["output"] = self._flow_output(ctx, results, status)
            save_snapshot(status)
        finally:
            ctx._stopping.set()
            ctx.services.close_all()

        pending_interactions = ctx.pending_interactions() if status == "waiting" else []
        if status == "waiting":
            ctx._emit_event(
                ev.RUN_WAITING,
                {"interactions": [i.model_dump(mode="json", fallback=str) for i in pending_interactions]},
            )
        else:
            output = state["output"]
            ctx._emit_event(
                ev.RUN_FINISHED,
                {
                    "status": status,
                    "output": truncate(output) if _jsonable(output) else str(output),
                    "error": state["error"],
                    "cancel_reason": ctx.cancel_reason if ctx.cancelled else None,
                },
            )
        return FlowResult(
            name=self.name,
            context_id=ctx.id,
            status=status,
            steps=[results.get(s.id) or StepResult(step_id=s.id, status="pending") for s in order],
            output=state["output"],
            error=state["error"],
            interactions=pending_interactions,
        )

    def _schedule(
        self,
        ctx: FlowContext,
        order: list[FlowStepSpec],
        preds: dict[str, list[str]],
        spec_by_id: dict[str, FlowStepSpec],
        pending: list[FlowStepSpec],
        running: dict[Future, _ScheduledStep],
        starting: list[_ScheduledStep],
        results: dict[str, StepResult],
        outputs: dict[str, Any],
        attempts: dict[str, int],
        breakpoints: set[str],
        workers: int,
        save_snapshot: Callable[[str], None],
    ) -> str:
        """The scheduling loop: starts ready steps and collects their results. Returns the status so far."""
        status = "failed" if any(r.status == "failed" for r in results.values()) else "success"
        suspended = False
        executor = (
            ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"flow-{self.name}")
            if workers > 1
            else _InlineExecutor()
        )

        def passes(step_id: str) -> bool:
            r = results.get(step_id)
            return r is not None and (
                r.status == "success"
                or (r.status == "failed" and spec_by_id[step_id].on_error == "continue")
                or (r.status == "skipped" and r.cause == WHEN_FALSE)
            )

        def blocker(step_id: str) -> tuple[str, str] | None:
            for p in preds[step_id]:
                r = results.get(p)
                if r is None or passes(p) or r.status in ("waiting", "pending"):
                    continue
                return p, r.status
            return None

        try:
            while True:
                # skip the steps below a failed, skipped, aborted or cancelled step (repeats down the graph)
                changed = True
                while changed:
                    changed = False
                    for spec in list(pending):
                        b = blocker(spec.id)
                        if b:
                            cause = f"'{b[0]}' {b[1]}"
                            pending.remove(spec)
                            results[spec.id] = StepResult(step_id=spec.id, status="skipped", cause=cause)
                            ctx._emit_event(ev.STEP_SKIPPED, {"cause": cause}, step_id=spec.id)
                            changed = True

                # start every ready step (all predecessors passed), in execution order
                progressed = False  # a step was skipped by its condition: its dependents may be ready now
                if not ctx.stopping and not suspended:
                    for spec in list(pending):
                        if len(running) + len(starting) >= workers:
                            break
                        if all(passes(p) for p in preds[spec.id]):
                            pending.remove(spec)
                            if spec.when is not None:
                                skip = self._check_condition(ctx, spec, results, outputs)
                                if skip:
                                    progressed = True
                                    if results[spec.id].status == "failed":
                                        if status != "aborted":
                                            status = "failed"
                                        if self.fail_fast and spec.on_error == "stop":
                                            ctx._stopping.set()
                                    continue
                            attempts[spec.id] = attempts.get(spec.id, 0) + 1
                            starting.append(
                                _ScheduledStep(
                                    spec,
                                    spec.id in breakpoints or spec.pause_before,
                                    StepContext(ctx, spec.id, attempts[spec.id]),
                                )
                            )
                    if starting:
                        save_snapshot("running")
                    while starting:
                        # the inline executor runs the step right here, so it is removed from `starting` after
                        step = starting[0]
                        step_input = _step_input(preds[step.spec.id], outputs, ctx.input)
                        future = executor.submit(self._execute_step, step, step_input)
                        running[future] = starting.pop(0)
                if not running:
                    if progressed:
                        continue
                    break

                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=lambda f: order.index(running[f].spec)):
                    spec = running.pop(future).spec
                    result = future.result()
                    if result.attempt:
                        attempts[spec.id] = result.attempt
                    results[spec.id] = result
                    outputs[spec.id] = result.output
                    if result.status == "success":
                        ctx.results[spec.id] = result.output
                    elif result.status == "aborted":
                        status = "aborted"
                        ctx._stopping.set()
                    elif result.status == "waiting":
                        suspended = True
                    elif result.status in ("failed", "cancelled") and not ctx.cancelled:
                        if status != "aborted":
                            status = "failed"
                        if self.fail_fast and spec.on_error == "stop":
                            ctx._stopping.set()
                save_snapshot("running")
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        return status

    @staticmethod
    def _check_condition(
        ctx: FlowContext, spec: FlowStepSpec, results: dict[str, StepResult], outputs: dict[str, Any]
    ) -> bool:
        """Evaluate the step's `when:`; records a skipped (false) or failed (error) result and returns True then"""
        try:
            if ctx.condition(spec.when):
                return False
            results[spec.id] = StepResult(step_id=spec.id, status="skipped", cause=WHEN_FALSE)
            ctx._emit_event(ev.STEP_SKIPPED, {"cause": WHEN_FALSE, "when": spec.when}, step_id=spec.id)
        except Exception as e:
            error = ctx.redactor.redact(f"when: {type(e).__name__}: {e}")
            now = datetime.now(UTC)
            results[spec.id] = StepResult(
                step_id=spec.id, status="failed", error=error, started_at=now, finished_at=now
            )
            ctx._emit_event(ev.STEP_FINISHED, {"status": "failed", "error": error, "duration": 0.0}, step_id=spec.id)
        outputs[spec.id] = None
        return True

    def _flow_output(self, ctx: FlowContext, results: dict[str, StepResult], status: str) -> Any:
        """The explicit `output:` (resolved only for a successful run), else the leaf output(s)"""
        if self.output is not None:
            if status != "success":
                return None
            try:
                return ctx.resolve(self.output)
            except Exception as e:
                ctx.warn(f"Cannot resolve the flow output: {e}")
                return None
        leaves = self.leaves()
        outs = {leaf: results[leaf].output for leaf in leaves if leaf in results and results[leaf].status == "success"}
        if len(leaves) == 1:
            return outs.get(leaves[0])
        return outs

    def _execute_step(self, step: _ScheduledStep, input_data: Any) -> StepResult:
        """Run a step, retrying it as its `retry:` says"""
        spec = step.spec
        result = self._attempt_step(step, input_data)
        retry = spec.retry
        while (
            retry is not None
            and result.status == "failed"
            and step.ctx.attempt < retry.attempts
            and not step.ctx.flow.stopping
        ):
            flow_ctx = step.ctx.flow
            attempt = step.ctx.attempt + 1
            delay = retry.delay_before(attempt)
            flow_ctx._emit_event(
                ev.STEP_RETRY,
                {"attempt": attempt, "of": retry.attempts, "error": result.error, "delay": delay},
                step_id=spec.id,
                attempt=step.ctx.attempt,
            )
            deadline = time.monotonic() + delay
            while time.monotonic() < deadline and not flow_ctx.stopping:
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
            if flow_ctx.stopping:
                break
            # a retry doesn't pause again at a breakpoint
            step = _ScheduledStep(spec, False, StepContext(flow_ctx, spec.id, attempt))
            result = self._attempt_step(step, input_data)
        return result

    def _run_processor(self, spec: FlowStepSpec, input_data: Any, ctx: StepContext) -> Any:
        """Run the step's processor once, or once per item with `foreach:`"""
        cls = get_step_processor_class(spec.processor)

        def run_once(c: StepContext) -> Any:
            processor = cls(config=c.resolve(spec.config))
            output = self._drive(processor, input_data, c)
            if c.timed_out:
                raise TimeoutError(f"Step timed out after {spec.timeout}s")
            if processor.output_model:
                output = processor.output_model.model_validate(output)
            return _dump(output)

        if spec.foreach is None:
            return run_once(ctx)
        items = ctx.resolve(spec.foreach)
        if isinstance(items, dict):
            items = [{"key": k, "value": v} for k, v in items.items()]
        elif items is None:
            items = []
        elif not isinstance(items, (list, tuple)):
            raise FlowError(f"foreach needs a list, got {type(items).__name__}")
        outputs = []
        for index, item in enumerate(items):
            if ctx.stopping:
                raise FlowCancelled("cancelled")
            ctx.emit("progress", {"index": index, "count": len(items)})
            try:
                outputs.append(run_once(ctx.for_item(index, item, len(items))))
            except FlowSuspended, FlowAborted, FlowCancelled:
                raise
            except Exception as e:
                raise type(e)(f"item {index}: {e}") if _rebuildable(e) else FlowError(f"item {index}: {e}") from e
        return outputs

    def _attempt_step(self, step: _ScheduledStep, input_data: Any) -> StepResult:
        spec, ctx = step.spec, step.ctx
        flow_ctx = ctx.flow
        started_at = datetime.now(UTC)
        started = time.monotonic()
        timer = None
        tb = None
        locks = [lock for sid in self.step_service_ids(spec) if (lock := flow_ctx.services.step_lock(sid))]
        flow_ctx._emit_event(
            ev.STEP_STARTED,
            {"processor": spec.processor, "name": spec.name, "config": truncate(_resolved_preview(ctx, spec.config))},
            step_id=spec.id,
            attempt=ctx.attempt,
        )
        acquired = []
        try:
            for lock in locks:
                lock.acquire()
                acquired.append(lock)
            if spec.timeout:
                timer = threading.Timer(spec.timeout, ctx.cancel_step, kwargs={"timed_out": True})
                timer.daemon = True
                timer.start()
            approved = True
            if step.pause:
                approved = ctx.interact(
                    Interaction(
                        id=f"{spec.id}:pause", kind="approve", prompt=f"Run step '{spec.id}' ({spec.processor})?"
                    )
                )
            if not approved:
                result = StepResult(step_id=spec.id, status="skipped", cause="rejected at breakpoint")
            else:
                output = self._run_processor(spec, input_data, ctx)
                result = StepResult(step_id=spec.id, status="success", output=output)
        except FlowSuspended as e:
            result = StepResult(step_id=spec.id, status="waiting", waiting_for=e.interaction.id)
        except FlowAborted as e:
            result = StepResult(step_id=spec.id, status="aborted", error=str(e))
        except FlowCancelled as e:
            if ctx.timed_out:
                result = StepResult(
                    step_id=spec.id, status="failed", error=f"TimeoutError: Step timed out after {spec.timeout}s"
                )
            else:
                result = StepResult(step_id=spec.id, status="cancelled", error=str(e) or "cancelled")
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            if ctx.timed_out and not isinstance(e, TimeoutError):
                error = f"TimeoutError: Step timed out after {spec.timeout}s ({error})"
            error = flow_ctx.redactor.redact(error)
            logger.warning("Step '%s' failed: %s", spec.id, error)
            result = StepResult(step_id=spec.id, status="failed", error=error)
            tb = flow_ctx.redactor.redact(traceback.format_exc())
        finally:
            if timer is not None:
                timer.cancel()
            for lock in reversed(acquired):
                lock.release()
        result.duration = time.monotonic() - started
        result.attempt = ctx.attempt
        result.started_at = started_at
        result.finished_at = datetime.now(UTC)
        data: dict[str, Any] = {
            "status": result.status,
            "error": result.error,
            "duration": result.duration,
            "started_at": started_at.isoformat(),
            "finished_at": result.finished_at.isoformat(),
        }
        if result.cause:
            data["cause"] = result.cause
        if result.waiting_for:
            data["waiting_for"] = result.waiting_for
        if tb:
            data["traceback"] = tb
        flow_ctx._emit_event(ev.STEP_FINISHED, data, step_id=spec.id, attempt=ctx.attempt)
        return result

    @staticmethod
    def _drive(step: FlowProcessor, input_data: Any, ctx: StepContext) -> Any:
        gen = step.process(input_data, ctx)
        if not inspect.isgenerator(gen):
            return gen
        try:
            while True:
                try:
                    event = next(gen)
                except StopIteration as stop:
                    return stop.value
                if not isinstance(event, StepEvent):
                    event = StepEvent(type="data", data=event)
                ctx.emit(event.type, event.data)
                if ctx.timed_out or ctx.flow.cancelled:
                    raise FlowCancelled("cancelled")
        finally:
            gen.close()


def _config_diagnostics(
    model: type[pydantic.BaseModel], config: dict, label: str, path: str, step_id: str | None = None
) -> list[Diagnostic]:
    """Config validation errors, ignoring values that contain a ${...} reference (unknown until run time)"""
    try:
        model.model_validate(config)
        return []
    except pydantic.ValidationError as e:
        diags = []
        for err in e.errors():
            loc = tuple(err["loc"])
            value: Any = config
            for part in loc:
                if isinstance(value, dict) and part in value:
                    value = value[part]
                elif isinstance(value, list) and isinstance(part, int) and part < len(value):
                    value = value[part]
                else:
                    break
                if isinstance(value, str) and _has_reference(value):
                    break
            if isinstance(value, str) and _has_reference(value):
                continue
            field = _loc(loc)
            diags.append(
                Diagnostic(
                    severity="error",
                    message=f"{label}: config{'.' + field if field else ''}: {err['msg']}",
                    step_id=step_id,
                    path=f"{path}.{field}" if field else path,
                )
            )
        return diags


def _resolved_preview(ctx: StepContext, value: Any) -> Any:
    """
    The config as the step will get it, for the step.started event. References that don't resolve
    (yet) and ${services...} references (resolving them would open the service) stay as they are.
    """
    if isinstance(value, dict):
        return {k: _resolved_preview(ctx, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_resolved_preview(ctx, v) for v in value]
    if not isinstance(value, str) or not _has_reference(value):
        return value

    def lookup(ref: str) -> Any:
        if ref.strip().startswith("services."):
            raise FlowError("not resolved in previews")
        return ctx.lookup(ref)

    m = _REF_FULL.fullmatch(value)
    if m:
        try:
            return lookup(m.group(1))
        except Exception:
            return value

    def repl(m: re.Match) -> str:
        if m.group(0).startswith("$$"):
            return m.group(0)
        try:
            v = lookup(m.group(1))
        except Exception:
            return m.group(0)
        return v if isinstance(v, str) else json.dumps(v, default=str)

    return _REF.sub(repl, value)


def _rebuildable(e: Exception) -> bool:
    """Whether type(e)(message) gives an equivalent exception (to prefix the message of a foreach item)"""
    try:
        return type(e)("x").args == ("x",) and type(e) is not FlowError
    except Exception:
        return False


def _jsonable(value: Any) -> bool:
    try:
        json.dumps(value)
        return True
    except TypeError, ValueError:
        return False


def _step_input(step_preds: list[str], outputs: dict[str, Any], flow_input: Any) -> Any:
    if not step_preds:
        return flow_input
    if len(step_preds) == 1:
        return outputs[step_preds[0]]
    return {p: outputs[p] for p in step_preds}


class _InlineExecutor:
    """Runs submitted calls immediately in the calling thread (max_workers=1)"""

    def submit(self, fn: Callable, *args: Any) -> Future:
        future: Future = Future()
        try:
            future.set_result(fn(*args))
        except BaseException as e:
            future.set_exception(e)
        return future

    def shutdown(self, wait: bool = True, cancel_futures: bool = False):
        pass


def _dump(value: Any) -> Any:
    return value.model_dump() if isinstance(value, pydantic.BaseModel) else value

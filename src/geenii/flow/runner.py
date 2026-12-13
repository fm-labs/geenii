"""
FlowRunner: runs flows with persistence (RunStore), in the foreground or a background thread,
and handles cancel, answers to interactions and resume.

The CLI uses it in-process; the daemon will use it for API runs (FlowRunnerService).
"""

import logging
import threading
import uuid
from collections.abc import Callable, Iterable
from typing import Any

from geenii.flow import events as ev
from geenii.flow.errors import FlowError
from geenii.flow.events import FlowEvent
from geenii.flow.flow import FINISHED_RUN_STATUSES, Flow, FlowContext, FlowResult, FlowSnapshot
from geenii.flow.interaction import Responder, validate_answer
from geenii.flow.secrets import MASK
from geenii.flow.store import RunStore, _pid_alive

logger = logging.getLogger(__name__)

# seconds between checks for a cancel request from another process
CANCEL_POLL = 0.5


def new_run_id() -> str:
    return uuid.uuid4().hex


class _ActiveRun:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.ctx: FlowContext | None = None
        self.thread: threading.Thread | None = None
        self.done = threading.Event()
        self.result: FlowResult | None = None
        self.error: BaseException | None = None
        self.ready = threading.Event()  # set once ctx is known
        self.saved = threading.Event()  # set once the run is in the store


class FlowRunner:
    """
    Runs flows and records them in a RunStore (none: nothing is persisted, as with `flow run --no-store`).

    responder: answers interactions live (e.g. the CLI's terminal prompt); without one, interactions
    suspend the run. live_answers: steps that block for an answer (tool approvals) wait for answer().
    on_event: called with every event (after it was stored).
    """

    def __init__(
        self,
        store: RunStore | None = None,
        *,
        responder: Responder | None = None,
        on_event: Callable[[FlowEvent], None] | None = None,
        live_answers: bool = True,
    ):
        self.store = store
        self.responder = responder
        self.on_event = on_event
        self.live_answers = live_answers
        self._active: dict[str, _ActiveRun] = {}
        self._lock = threading.Lock()

    # --- public API ---

    def start(
        self,
        flow: Flow,
        input_data: Any = None,
        *,
        variables: dict | None = None,
        env: dict[str, str] | None = None,
        breakpoints: Iterable[str] = (),
        run_id: str | None = None,
        max_workers: int | None = None,
        background: bool = False,
        flow_path: str | None = None,
        parent_run_id: str | None = None,
        depth: int = 0,
        trigger: dict | None = None,
        shared_services: dict | None = None,
    ) -> str:
        """
        Start a run; returns its id. In the foreground it returns when the run finished or suspended.
        A run id of a `queued` run in the store starts that run.
        """
        run_id = run_id or new_run_id()
        if self.store is not None and self.store.exists(run_id) and self.store.get(run_id).status != "queued":
            raise FlowError(f"Run '{run_id}' already exists")
        if variables:
            flow = _with_vars(flow, variables)
        kwargs = dict(
            input_data=input_data,
            context_id=run_id,
            env=env,
            breakpoints=breakpoints,
            max_workers=max_workers,
            flow_path=flow_path,
            parent_run_id=parent_run_id,
            depth=depth,
            trigger=trigger,
            shared_services=shared_services,
        )
        if self.store is not None and self.store.exists(run_id):
            kwargs["seq_start"] = self.store.last_seq(run_id)  # after the queued run's events
        self._launch(flow, run_id, kwargs, background)
        return run_id

    def resume(
        self,
        run_id: str,
        *,
        flow: Flow | None = None,
        force: bool = False,
        rerun_failed: bool = True,
        answers: dict[str, Any] | None = None,
        reason: Any = None,
        background: bool = False,
        depth: int = 0,
    ) -> str:
        """
        Continue a waiting, failed or cancelled run: successful steps are kept, the rest runs again
        (failed ones only if rerun_failed). flow: the current definition; if its version differs from
        the run's, resuming is refused unless force. Without flow, the run's stored definition is used.
        """
        store = self._require_store()
        if self.is_active(run_id):
            raise FlowError(f"Run '{run_id}' is still running")
        snap = store.get(run_id)
        if snap.status == "running" and _pid_alive(snap.pid):
            raise FlowError(f"Run '{run_id}' is running in another process (pid {snap.pid})")
        if snap.status == "success":
            raise FlowError(f"Run '{run_id}' already succeeded")
        if flow is None:
            flow = snap.to_flow()
        elif snap.flow_version and flow.version_hash() != snap.flow_version and not force:
            raise FlowError(
                f"The flow '{flow.name}' changed since run '{run_id}' started; use force to resume with the new definition"
            )
        store.clear_cancel(run_id)
        env = {k: v for k, v in snap.env_overrides.items() if v != MASK}
        kwargs = dict(
            resume=snap,
            rerun_failed=rerun_failed,
            answers=answers,
            env=env,
            seq_start=store.last_seq(run_id),
            resume_reason=reason,
            depth=depth,
        )
        self._launch(flow, run_id, kwargs, background)
        return run_id

    def answer(
        self,
        run_id: str,
        interaction_id: str,
        answer: Any,
        *,
        resume: bool = True,
        background: bool = False,
    ) -> str:
        """
        Answer an interaction. A step of an active run that blocks for it gets it right away.
        A waiting run stores the answer and is resumed once no interaction is pending (if resume).
        Returns "delivered", "resumed" or "stored". Raises InvalidAnswer, FlowError.
        """
        with self._lock:
            active = self._active.get(run_id)
        if active is not None and active.ctx is not None:
            try:
                active.ctx.deliver_answer(interaction_id, answer)
                return "delivered"
            except KeyError:
                raise FlowError(f"Run '{run_id}' has no interaction '{interaction_id}'") from None

        store = self._require_store()
        snap = store.get(run_id)
        if snap.status != "waiting":
            raise FlowError(f"Run '{run_id}' is not waiting (status {snap.status})")
        interaction = next((i for i in snap.interactions if i.id == interaction_id), None)
        if interaction is None:
            raise FlowError(f"Run '{run_id}' has no interaction '{interaction_id}'")
        if interaction_id in snap.answers:
            raise FlowError(f"Interaction '{interaction_id}' is already answered")
        answer = validate_answer(interaction, answer)
        seq = store.last_seq(run_id) + 1
        store.append_event(
            run_id,
            FlowEvent(
                seq=seq,
                ts=_now(),
                run_id=run_id,
                type=ev.INTERACTION_ANSWERED,
                step_id=interaction.step_id,
                parent_run_id=snap.parent_run_id,
                data={"id": interaction_id, "answer": MASK if interaction.secret else answer},
            ),
        )
        answers = dict(snap.answers)
        answers[interaction_id] = MASK if interaction.secret else answer
        snap = snap.model_copy(update={"answers": answers, "updated_at": _now()})
        store.save_snapshot(snap)
        if resume and not snap.pending_interactions:
            # secret answers aren't stored: hand them to the resumed run directly
            self.resume(
                run_id,
                rerun_failed=False,
                answers={interaction_id: answer},
                reason={"interaction": interaction_id},
                background=background,
            )
            return "resumed"
        return "stored"

    def cancel(self, run_id: str, reason: str = "cancelled") -> str:
        """
        Cancel a run. Returns "cancelling" (active here or in another process: it stops soon)
        or "cancelled" (a waiting or stale run was marked cancelled).
        """
        with self._lock:
            active = self._active.get(run_id)
        if active is not None:
            active.ready.wait(5)
            if active.ctx is not None:
                active.ctx.cancel(reason)
                return "cancelling"
        store = self._require_store()
        snap = store.get(run_id)
        if snap.status in FINISHED_RUN_STATUSES:
            raise FlowError(f"Run '{run_id}' already ended ({snap.status})")
        if snap.status == "running" and _pid_alive(snap.pid):
            store.request_cancel(run_id)
            return "cancelling"
        # waiting, queued, or left running by a process that died
        now = _now()
        store.save_snapshot(snap.model_copy(update={"status": "cancelled", "updated_at": now, "finished_at": now}))
        store.append_event(
            run_id,
            FlowEvent(
                seq=store.last_seq(run_id) + 1,
                ts=now,
                run_id=run_id,
                type=ev.RUN_FINISHED,
                parent_run_id=snap.parent_run_id,
                data={"status": "cancelled", "output": None, "error": None, "cancel_reason": reason},
            ),
        )
        return "cancelled"

    def wait(self, run_id: str, timeout: float | None = None) -> FlowResult | None:
        """Wait for a background run of this runner; returns its result (None on timeout or if unknown)"""
        with self._lock:
            active = self._active.get(run_id)
        if active is None:
            return None
        if not active.done.wait(timeout):
            return None
        if active.error is not None:
            raise active.error
        return active.result

    def is_active(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._active

    def active_runs(self) -> list[str]:
        with self._lock:
            return list(self._active)

    def mark_interrupted(self) -> list[str]:
        """Mark runs left `running` by a process that died as failed (on daemon start). Returns their ids."""
        store = self._require_store()
        marked = []
        for snap in store.list(status="running"):
            if snap.context_id in self._active or _pid_alive(snap.pid):
                continue
            now = _now()
            store.save_snapshot(
                snap.model_copy(
                    update={"status": "failed", "error": "interrupted", "updated_at": now, "finished_at": now}
                )
            )
            marked.append(snap.context_id)
        return marked

    # --- internals ---

    def _require_store(self) -> RunStore:
        if self.store is None:
            raise FlowError("This runner has no run store")
        return self.store

    def _launch(self, flow: Flow, run_id: str, kwargs: dict, background: bool):
        active = _ActiveRun(run_id)
        with self._lock:
            if run_id in self._active:
                raise FlowError(f"Run '{run_id}' is already running")
            self._active[run_id] = active
        if background:
            active.thread = threading.Thread(
                target=self._execute, args=(flow, active, kwargs), name=f"flow-run-{run_id[:8]}", daemon=True
            )
            active.thread.start()
            # return once the run can be read from the store (or it ended early)
            while not active.saved.wait(0.05):
                if active.done.is_set():
                    break
            if active.error is not None and active.done.is_set():
                raise active.error
        else:
            self._execute(flow, active, kwargs)
            if active.error is not None:
                raise active.error

    def _execute(self, flow: Flow, active: _ActiveRun, kwargs: dict):
        store = self.store
        run_id = active.run_id
        watcher_stop = threading.Event()

        def on_event(event: FlowEvent):
            if store is not None:
                store.append_event(run_id, event)
            if self.on_event is not None:
                self.on_event(event)

        def on_start(ctx: FlowContext):
            ctx.store = store
            active.ctx = ctx
            active.ready.set()
            if store is not None:
                threading.Thread(
                    target=self._watch_cancel, args=(store, run_id, ctx, watcher_stop), daemon=True
                ).start()

        def on_snapshot(snapshot: FlowSnapshot):
            store.save_snapshot(snapshot)
            active.saved.set()

        try:
            active.result = flow.run(
                on_event=on_event,
                snapshot=on_snapshot if store is not None else None,
                responder=self.responder,
                live_answers=self.live_answers,
                on_start=on_start,
                owner=store.user if store is not None else None,
                **kwargs,
            )
        except BaseException as e:
            active.error = e
            logger.warning("Flow run '%s' failed to run: %s", run_id, e)
        finally:
            watcher_stop.set()
            active.ready.set()
            active.saved.set()
            if store is not None:
                store.clear_cancel(run_id)
            with self._lock:
                self._active.pop(run_id, None)
            try:
                self._resume_if_answered(active)
            finally:
                active.done.set()

    def _resume_if_answered(self, active: _ActiveRun):
        """A run that suspended while its interactions were answered (answer() raced the suspend) resumes now"""
        result, ctx = active.result, active.ctx
        if self.store is None or result is None or ctx is None or result.status != "waiting" or result.interactions:
            return
        logger.info("Flow run '%s' was answered while suspending; resuming it", active.run_id)
        try:
            self.resume(
                active.run_id,
                rerun_failed=False,
                answers=dict(ctx.answers),  # includes secret answers, which aren't stored
                reason={"answered_while_suspending": True},
                depth=ctx.depth,
            )
        except Exception as e:
            logger.warning("Cannot resume flow run '%s': %s", active.run_id, e)

    @staticmethod
    def _watch_cancel(store: RunStore, run_id: str, ctx: FlowContext, stop: threading.Event):
        while not stop.wait(CANCEL_POLL):
            try:
                if store.cancel_requested(run_id):
                    ctx.cancel("cancel requested")
                    return
            except Exception:
                return


def _with_vars(flow: Flow, variables: dict) -> Flow:
    copy = Flow.from_dict(flow.to_dict())
    copy.variables.update(variables)
    return copy


def _now():
    from datetime import UTC, datetime

    return datetime.now(UTC)

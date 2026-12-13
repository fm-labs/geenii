import re
import threading
from pathlib import Path
from typing import Any

import pydantic

from geenii.flow.errors import FlowCancelled, FlowSuspended
from geenii.flow.flow import Flow, FlowContext, FlowProcessor, register_processor
from geenii.flow.interaction import Interaction

MAX_DEPTH = 8
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


class SubflowConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    flow: str = pydantic.Field(..., description="Name of a flow, or a file path (relative to this flow's file)")
    input: Any = pydantic.Field(None, description="Input of the sub-flow; default: the step input")
    vars: dict[str, Any] = pydantic.Field({}, description="Variables of the sub-flow (override its vars)")
    env: dict[str, str] = pydantic.Field({}, description="Env overrides for the sub-flow")
    max_workers: int | None = pydantic.Field(None, ge=1)


def load_subflow(ref: str, parent_path: str | None) -> tuple[Flow, str | None]:
    """A flow by name (flow dirs) or path; relative paths are relative to the parent flow's file"""
    from geenii.g import init_flow_registry

    looks_like_path = "/" in ref or Path(ref).suffix.lower() in (".yaml", ".yml", ".json", ".toml")
    if looks_like_path:
        path = Path(ref).expanduser()
        if not path.is_absolute() and parent_path:
            path = Path(parent_path).parent / path
        return Flow.from_file(path), str(path.resolve())
    spec = init_flow_registry().get(ref)
    if spec is None:
        raise ValueError(f"Flow '{ref}' not found")
    return Flow.from_file(spec.filepath), str(spec.filepath)


def subflow_run_id(ctx: FlowContext) -> str:
    return f"{ctx.id}.{_UNSAFE.sub('_', ctx.key)}"


@register_processor("flow")
class SubflowProcessor(FlowProcessor):
    """
    Runs another flow as a sub-flow; the output is the sub-flow's output.

    The sub-flow's interactions are asked through this step, so answering them resumes both. With a run store the sub-flow is its own run
    ("<run id>.<step id>", with this run as parent) and a resumed parent continues it.
    """

    config_model = SubflowConfig
    title = "Sub-flow"
    category = "control"
    icon = "workflow"

    def process(self, input_data: Any, ctx: FlowContext):
        c: SubflowConfig = self.config
        if ctx.depth >= MAX_DEPTH:
            raise RuntimeError(f"Sub-flows are nested more than {MAX_DEPTH} levels deep")
        flow, path = load_subflow(c.flow, ctx.flow_path)
        if c.vars:
            flow.variables.update(c.vars)
        child_input = input_data if c.input is None else c.input
        run_id = subflow_run_id(ctx)
        prefix = f"{ctx.key}:"

        def responder(interaction: Interaction) -> Any:
            proxied = interaction.model_copy(
                update={
                    "id": f"{prefix}{interaction.id}",
                    "prompt": f"[{flow.name}] {interaction.prompt}",
                    "step_id": None,
                }
            )
            # never blocks: without a live responder the sub-flow and this step suspend (a tool approval
            # asked inside the sub-flow is then denied, as nobody can answer it during the agent's turn)
            return ctx.interact(proxied)

        ctx.emit("subflow", {"run_id": run_id, "flow": flow.name, "path": path})
        stop = threading.Event()
        child: dict[str, Any] = {}
        store = ctx.store
        try:
            if store is not None:
                status, output, error = self._run_stored(
                    store, flow, path, run_id, child_input, c, ctx, responder, stop, child
                )
            else:
                status, output, error = self._run_inline(
                    flow, path, run_id, child_input, c, ctx, responder, stop, child
                )
        finally:
            stop.set()
        ctx.emit("subflow", {"run_id": run_id, "flow": flow.name, "status": status})
        if status == "waiting":
            pending = [i for i in ctx.pending_interactions() if i.id.startswith(prefix)]
            if pending:
                raise FlowSuspended(pending[0])
            raise RuntimeError(f"Sub-flow '{flow.name}' is waiting")
        if status == "cancelled":
            raise FlowCancelled(f"Sub-flow '{flow.name}' was cancelled")
        if status != "success":
            raise RuntimeError(f"Sub-flow '{flow.name}' (run {run_id}) {status}" + (f": {error}" if error else ""))
        return output

    @staticmethod
    def _watch(ctx: FlowContext, stop: threading.Event, cancel) -> None:
        def run():
            while not stop.wait(0.1):
                if ctx.stopping:
                    cancel()
                    return

        threading.Thread(target=run, daemon=True).start()

    def _run_inline(self, flow, path, run_id, child_input, c, ctx, responder, stop, child):
        def on_start(child_ctx: FlowContext):
            child["ctx"] = child_ctx

        self._watch(ctx, stop, lambda: child.get("ctx") and child["ctx"].cancel("parent stopped"))
        result = flow.run(
            child_input,
            context_id=run_id,
            env={**ctx.process_env, **c.env},
            responder=responder,
            max_workers=c.max_workers,
            on_start=on_start,
            parent_run_id=ctx.id,
            flow_path=path,
            depth=ctx.depth + 1,
        )
        return result.status, result.output, result.error or _first_error(result.steps)

    def _run_stored(self, store, flow, path, run_id, child_input, c, ctx, responder, stop, child):
        from geenii.flow.runner import FlowRunner

        runner = FlowRunner(store, responder=responder, live_answers=False)
        self._watch(ctx, stop, lambda: runner.is_active(run_id) and runner.cancel(run_id, "parent stopped"))
        if store.exists(run_id):
            snap = store.get(run_id)
            if snap.status == "success":
                return snap.status, snap.output, None
            runner.resume(run_id, flow=flow, force=True, reason={"parent": ctx.id}, depth=ctx.depth + 1)
        else:
            runner.start(
                flow,
                child_input,
                variables=None,
                env={**{k: v for k, v in ctx.process_env.items() if k in flow.env or k in flow.secrets}, **c.env},
                run_id=run_id,
                max_workers=c.max_workers,
                flow_path=path,
                parent_run_id=ctx.id,
                depth=ctx.depth + 1,
            )
        snap = store.get(run_id)
        return snap.status, snap.output, snap.error or _first_error(snap.steps)


def _first_error(steps) -> str | None:
    return next((f"step '{s.step_id}': {s.error}" for s in steps if s.status == "failed" and s.error), None)

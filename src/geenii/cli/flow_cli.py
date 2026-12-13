import importlib
import json
import os
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import click

from geenii.flow import (
    Flow,
    FlowError,
    FlowEvent,
    FlowSnapshot,
    Interaction,
    InvalidAnswer,
    list_processor_types,
    list_service_types,
)
from geenii.flow.store import RunStore, parse_duration

# exit code of `flow run` (and answer/resume) when the run waits for an interaction
EXIT_WAITING = 3


def _parse_value(value: str):
    """Parse a value as JSON, falling back to the plain string"""
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _import_modules(modules: tuple[str, ...]):
    for module in modules:
        try:
            importlib.import_module(module)
        except ImportError as e:
            raise click.ClickException(f"Cannot import module '{module}': {e}")


def _flow_path(name_or_path: str) -> str:
    """A flow file path, or the file of the flow with that name in the flow dirs"""
    if os.path.isfile(name_or_path):
        return name_or_path
    from geenii.config import flow_dirs
    from geenii.g import init_flow_registry

    spec = init_flow_registry().get(name_or_path)
    if spec is None:
        dirs = ", ".join(flow_dirs())
        raise click.ClickException(f"No flow file or flow named '{name_or_path}' (flow dirs: {dirs})")
    return spec.filepath


def _load_flow(name_or_path: str, modules: tuple[str, ...]) -> tuple[Flow, str]:
    _import_modules(modules)
    path = _flow_path(name_or_path)
    try:
        return Flow.from_file(path), path
    except (FlowError, ValueError, KeyError) as e:
        # ValueError covers JSON/TOML syntax and pydantic validation errors
        raise click.ClickException(f"Invalid flow file '{path}': {e}")


def _store() -> RunStore:
    return RunStore()


def _print_event(event: FlowEvent):
    t, step, d = event.type, event.step_id, event.data
    if t == "step.started":
        attempt = f", attempt {event.attempt}" if event.attempt and event.attempt > 1 else ""
        click.echo(f"[{step}] start ({d['processor']}{attempt})", err=True)
    elif t == "step.finished":
        detail = d.get("error") or d.get("cause") or (f"waiting for {d['waiting_for']}" if d.get("waiting_for") else "")
        click.echo(f"[{step}] {d['status']}{': ' + detail if detail else ''}", err=True)
    elif t == "step.skipped":
        click.echo(f"[{step}] skipped: {d['cause']}", err=True)
    elif t == "run.warning":
        click.echo(f"warning: {d['message']}", err=True)
    elif t == "run.resumed":
        click.echo(f"[run] resumed ({event.run_id})", err=True)
    elif t == "interaction.requested":
        click.echo(f"[{step}] ? {d['prompt']} ({d['id']})", err=True)
    elif t == "interaction.answered":
        click.echo(f"[{step}] answered {d['id']}: {json.dumps(d['answer'], default=str)}", err=True)
    elif t in ("run.started", "run.finished", "run.waiting"):
        pass  # the summary is printed at the end
    else:
        name = t.removeprefix("step.")
        click.echo(f"[{step}] {name}: {d}", err=True)


def terminal_responder(interaction: Interaction):
    """Answers interactions on the terminal (prompts go to stderr)"""
    while True:
        try:
            if interaction.kind == "approve":
                default = interaction.default if isinstance(interaction.default, bool) else None
                return click.confirm(interaction.prompt, default=default, err=True)
            if interaction.kind == "choice":
                return click.prompt(
                    interaction.prompt,
                    type=click.Choice(interaction.choices or []),
                    default=interaction.default,
                    err=True,
                )
            schema = interaction.input_schema or {}
            if interaction.kind == "form" and schema.get("type") == "object" and schema.get("properties"):
                click.echo(interaction.prompt, err=True)
                answer = {}
                defaults = interaction.default if isinstance(interaction.default, dict) else {}
                for key, prop in schema["properties"].items():
                    label = prop.get("title") or key
                    value = click.prompt(
                        f"  {label}",
                        default=defaults.get(key, prop.get("default")),
                        hide_input=interaction.secret,
                        err=True,
                    )
                    answer[key] = value if prop.get("type", "string") == "string" else _parse_value(str(value))
                return answer
            value = click.prompt(
                interaction.prompt, default=interaction.default, hide_input=interaction.secret, err=True
            )
            if schema and schema.get("type", "string") != "string":
                return _parse_value(str(value))
            return value
        except InvalidAnswer as e:
            click.echo(f"  {e}", err=True)


def _responder(interactive: bool | None):
    if interactive is None:
        interactive = sys.stdin.isatty()
    return terminal_responder if interactive else None


def _parse_env(items: tuple[str, ...], env_files: tuple[str, ...]) -> dict[str, str]:
    env: dict[str, str] = {}
    for path in env_files:
        env.update(_read_env_file(path))
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"Expected KEY=VALUE, got '{item}'", param_hint="--env")
        env[key] = value
    return env


def _read_env_file(path: str) -> dict[str, str]:
    """KEY=VALUE lines; blank lines and # comments are skipped, `export ` and quotes are removed"""
    env = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        env[key.strip()] = value
    return env


def _print_snapshot_summary(snap: FlowSnapshot):
    click.echo(f"\nFlow '{snap.flow_name}' ({snap.context_id}): {snap.status}")
    if snap.error:
        click.echo(f"  error: {snap.error}")
    for step in _ordered_steps(snap):
        detail = step.error or step.cause or ""
        click.echo(f"  {step.step_id:20} {step.status:9} {step.duration:7.3f}s  {detail}".rstrip())
    _print_pending(snap)
    if snap.status != "waiting":
        click.echo("\nOutput:")
        click.echo(json.dumps(snap.output, indent=2, default=str))


def _print_pending(snap: FlowSnapshot):
    pending = snap.pending_interactions
    if not pending:
        return
    click.echo("\nWaiting for:")
    for i in pending:
        extra = f" [{', '.join(i.choices)}]" if i.choices else ""
        click.echo(f"  {i.id}  ({i.kind}) {i.prompt}{extra}")
    first = pending[0]
    click.echo(f"\nAnswer with: geenii flow answer {snap.context_id} {first.id} <VALUE>")


def _ordered_steps(snap: FlowSnapshot):
    from geenii.flow.flow import StepResult

    by_id = {s.step_id: s for s in snap.steps}
    ids = [s["id"] for s in snap.flow.get("steps", [])]
    try:
        ids = [s.id for s in snap.to_flow().execution_order()]
    except Exception:
        pass
    return [by_id.get(i) or StepResult(step_id=i, status="pending") for i in ids]


def _exit_for(status: str):
    if status == "waiting":
        raise SystemExit(EXIT_WAITING)
    if status != "success":
        raise SystemExit(1)


processor_module_option = click.option(
    "--processor-module",
    "-m",
    "processor_modules",
    multiple=True,
    metavar="MODULE",
    help="Import a Python module that registers custom processors or services (repeatable).",
)


@click.group()
def flow():
    """Run and inspect flows (step pipelines)."""


@flow.command()
@click.argument("flow_ref", metavar="NAME|PATH")
@click.option(
    "--input",
    "-i",
    "input_value",
    default=None,
    help="Flow input: JSON, a plain string, or '-' to read it from stdin.",
)
@click.option(
    "--var",
    "-v",
    "variables",
    multiple=True,
    metavar="KEY=VALUE",
    help="Set a flow variable (repeatable). VALUE is parsed as JSON if possible.",
)
@click.option(
    "--env",
    "-e",
    "env_items",
    multiple=True,
    metavar="KEY=VALUE",
    help="Set an env var for the run (repeatable); overrides the process env.",
)
@click.option(
    "--env-file",
    "env_files",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Read env vars from a .env file (repeatable; --env wins).",
)
@click.option("--break", "breakpoints", multiple=True, metavar="STEP", help="Pause before this step (repeatable).")
@click.option(
    "--max-workers",
    "-w",
    type=int,
    default=None,
    help="Number of steps that may run at the same time (overrides the flow file).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Print the full result as JSON.",
)
@click.option("--quiet", "-q", is_flag=True, default=False, help="Don't print step events.")
@click.option(
    "--snapshot",
    "-s",
    "snapshot_path",
    type=click.Path(dir_okay=False),
    default=None,
    help="Write the flow, its input and the step results to this JSON file while the flow runs and when it ends.",
)
@click.option("--context-id", "--run-id", "context_id", default=None, help="Id of the run (default: a generated id).")
@click.option(
    "--interactive/--no-interactive",
    default=None,
    help="Answer interactions on the terminal (default: if stdin is a terminal). "
    "Without, the run suspends and waits for `geenii flow answer`.",
)
@click.option("--no-store", is_flag=True, default=False, help="Don't record the run in the run store.")
@click.option(
    "--daemon",
    "in_daemon",
    is_flag=True,
    default=False,
    help="Run the flow in the geenii daemon and follow its events (needs a running daemon).",
)
@processor_module_option
def run(
    flow_ref,
    input_value,
    variables,
    env_items,
    env_files,
    breakpoints,
    max_workers,
    as_json,
    quiet,
    snapshot_path,
    context_id,
    interactive,
    no_store,
    in_daemon,
    processor_modules,
):
    """Run a flow: a flow file (.yaml/.yml, .json or .toml) or the name of a flow in the flow dirs.

    The run executes in this process and is recorded in the run store (see `flow runs`), unless --no-store.
    With --daemon it executes in the geenii daemon instead (this command follows its events and answers
    interactions on the terminal). Step events are printed to stderr. Exits with code 0 on success, 1 if
    the flow failed, was aborted or cancelled, and 3 if it waits for an interaction.
    """
    from geenii.flow.runner import FlowRunner

    f, path = _load_flow(flow_ref, processor_modules)

    for item in variables:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"Expected KEY=VALUE, got '{item}'", param_hint="--var")
        f.variables[key] = _parse_value(value)
    env = _parse_env(env_items, env_files)

    input_data = None
    if input_value == "-":
        input_data = _parse_value(sys.stdin.read())
    elif input_value is not None:
        input_data = _parse_value(input_value)

    responder = _responder(interactive)
    on_event = None if quiet else _print_event
    if in_daemon:
        if no_store or snapshot_path:
            raise click.UsageError("--daemon can't be combined with --no-store or --snapshot")
        snap = _run_in_daemon(f, path, input_data, env, breakpoints, max_workers, context_id, responder, on_event)
        click.echo(snap.to_json()) if as_json else _print_snapshot_summary(snap)
        _exit_for(snap.status)
        return
    try:
        if no_store:
            result = f.run(
                input_data=input_data,
                max_workers=max_workers,
                on_event=on_event,
                snapshot=snapshot_path,
                context_id=context_id,
                env=env,
                breakpoints=breakpoints,
                responder=responder,
                flow_path=str(Path(path).resolve()),
            )
            snap = None
        else:
            store = _store()
            runner = FlowRunner(store, responder=responder, on_event=on_event, live_answers=False)

            def on_snapshot_event(event: FlowEvent):
                if on_event:
                    on_event(event)

            runner.on_event = on_snapshot_event
            run_id = runner.start(
                f,
                input_data,
                env=env,
                breakpoints=breakpoints,
                run_id=context_id,
                max_workers=max_workers,
                flow_path=str(Path(path).resolve()),
            )
            snap = store.get(run_id)
            if snapshot_path:
                snap.save(snapshot_path)
            result = None
    except FlowError as e:
        raise click.ClickException(str(e))

    if result is not None:
        if as_json:
            click.echo(result.model_dump_json(indent=2, fallback=str))
        else:
            click.echo(f"\nFlow '{result.name}' ({result.context_id}): {result.status}")
            for step in result.steps:
                detail = step.error or step.cause or ""
                click.echo(f"  {step.step_id:20} {step.status:9} {step.duration:7.3f}s  {detail}".rstrip())
            if result.status != "waiting":
                click.echo("\nOutput:")
                click.echo(json.dumps(result.output, indent=2, default=str))
        _exit_for(result.status)
        return

    if as_json:
        click.echo(snap.to_json())
    else:
        _print_snapshot_summary(snap)
    _exit_for(snap.status)


def _run_in_daemon(f, path, input_data, env, breakpoints, max_workers, run_id, responder, on_event) -> FlowSnapshot:
    """Start the run in the daemon, print its events from the run store and answer interactions"""
    from geenii.daemon.client import DaemonClient
    from geenii.flow.service.base import load_shared_services
    from geenii.flow.store import DEFAULT_USER

    client = DaemonClient()
    if not client.is_available():
        raise click.ClickException("The geenii daemon is not running (start it with `geenii daemon start`)")
    store = _store()
    params = {
        "user": DEFAULT_USER,
        "definition": f.to_dict(),
        "flow_path": str(Path(path).resolve()),
        "input": input_data,
        "env": env,
        "breakpoints": list(breakpoints),
        "max_workers": max_workers,
        "run_id": run_id,
        "shared_services": {
            k: v.model_dump(by_alias=True, exclude_defaults=True) for k, v in load_shared_services().items()
        },
    }
    try:
        run_id = client.call("flow.start", params)["run_id"]
    except RuntimeError as e:
        raise click.ClickException(str(e))
    click.echo(f"[run] {run_id} started in the daemon", err=True)
    after = 0
    while True:
        try:
            for event in store.follow_events(run_id, after):
                after = event.seq
                if on_event:
                    on_event(event)
                if event.type == "interaction.requested" and responder is not None:
                    # a step blocks for it (tool approval) or the run will wait: answer it
                    _daemon_answer(client, run_id, event.data, responder)
        except KeyboardInterrupt:
            client.call("flow.cancel", {"run_id": run_id, "reason": "interrupted"})
            raise click.ClickException(f"Cancelled run {run_id}")
        snap = store.get(run_id)
        if snap.status in ("running", "queued"):
            continue  # resumed after an answer
        return snap


def _daemon_answer(client, run_id: str, data: dict, responder) -> None:
    interaction = Interaction.model_validate(data)
    answer = responder(interaction)
    try:
        client.call("flow.answer", {"run_id": run_id, "interaction_id": interaction.id, "answer": answer})
    except RuntimeError as e:
        click.echo(f"  {e}", err=True)


@flow.command()
@click.argument("flow_ref", metavar="NAME|PATH")
@click.option("--strict", is_flag=True, default=False, help="Treat warnings as errors.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the diagnostics as JSON.")
@processor_module_option
def validate(flow_ref, strict, as_json, processor_modules):
    """Check a flow and print its execution order.

    Checks the file, the graph (unknown steps in edges, cycles), the processor types and their configs,
    services, and ${...} references (to steps a step doesn't depend on, undeclared env vars and secrets).
    Warns about steps and tool policies that ask for approval. Exits with code 1 if there are errors
    (or warnings, with --strict).
    """
    _import_modules(processor_modules)
    path = _flow_path(flow_ref)
    try:
        f = Flow.from_file(path)
    except FlowError as e:
        diagnostics = getattr(e, "diagnostics", None) or []
        if as_json:
            click.echo(
                json.dumps(
                    [d.model_dump() for d in diagnostics] or [{"severity": "error", "message": str(e)}], indent=2
                )
            )
        else:
            for d in diagnostics or [e]:
                click.echo(f"error: {d}", err=True)
        raise SystemExit(1)

    diagnostics = f.validate()
    errors = [d for d in diagnostics if d.severity == "error"]
    warnings = [d for d in diagnostics if d.severity == "warning"]
    if as_json:
        click.echo(json.dumps([d.model_dump() for d in diagnostics], indent=2))
    else:
        for d in errors:
            click.echo(f"error: {d.message}", err=True)
        for d in warnings:
            click.echo(f"warning: {d.message}", err=True)
    if errors or (warnings and strict):
        raise SystemExit(1)
    if as_json:
        return

    preds = f.predecessors()
    click.echo(f"Flow '{f.name}' is valid ({len(f.steps)} steps, max_workers={f.max_workers})")
    click.echo("\nExecution order:")
    for step in f.execution_order():
        after = f"  (after {', '.join(preds[step.id])})" if preds[step.id] else ""
        click.echo(f"  {step.id} [{step.processor}]{after}")


GRAPH_IMAGE_FORMATS = ("svg", "png", "pdf")
GRAPH_SUFFIX_FORMATS = {
    ".mmd": "mermaid",
    ".mermaid": "mermaid",
    ".md": "mermaid",
    ".dot": "dot",
    ".gv": "dot",
    **{f".{f}": f for f in GRAPH_IMAGE_FORMATS},
}


@flow.command()
@click.argument("flow_ref", metavar="NAME|PATH")
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["mermaid", "dot", *GRAPH_IMAGE_FORMATS]),
    default=None,
    help="Output format. Default: from the --output file extension, else mermaid.",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False),
    default=None,
    help="Write to this file instead of stdout. Required for image formats.",
)
@click.option(
    "--direction",
    "-d",
    type=click.Choice(["LR", "TB", "RL", "BT"]),
    default="LR",
    help="Layout direction (default LR: left to right).",
)
@processor_module_option
def graph(flow_ref, fmt, output, direction, processor_modules):
    """Print the graph of a flow as Mermaid or Graphviz DOT, or render it to an image.

    Image formats (svg, png, pdf) are rendered with Graphviz, so the `dot` command must be installed.
    """
    f, _ = _load_flow(flow_ref, processor_modules)
    if fmt is None:
        fmt = GRAPH_SUFFIX_FORMATS.get(Path(output).suffix.lower(), "mermaid") if output else "mermaid"

    try:
        text = f.to_mermaid(direction) if fmt == "mermaid" else f.to_dot(direction)
    except FlowError as e:
        raise click.ClickException(str(e))

    if fmt in GRAPH_IMAGE_FORMATS:
        if not output:
            raise click.UsageError(f"--output is required for format '{fmt}'")
        dot = shutil.which("dot")
        if not dot:
            raise click.ClickException(
                "Graphviz 'dot' not found; install Graphviz (e.g. `brew install graphviz`) "
                "or use --format dot / mermaid"
            )
        proc = subprocess.run(
            [dot, f"-T{fmt}", "-o", output],
            input=text,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise click.ClickException(f"dot failed: {proc.stderr.strip()}")
        click.echo(f"Wrote {output}", err=True)
    elif output:
        Path(output).write_text(text)
        click.echo(f"Wrote {output}", err=True)
    else:
        click.echo(text, nl=False)


@flow.command(name="list")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the flows as JSON.")
def list_flows(as_json):
    """List the flows in ~/.geenii/flows and the working directory's .geenii/flows (which overrides the user's)."""
    from geenii.config import flow_dirs
    from geenii.g import init_flow_registry

    flows = init_flow_registry().unique()
    if as_json:
        click.echo(json.dumps([{"name": f.name, "filepath": f.filepath, "source": f.source} for f in flows], indent=2))
        return
    if not flows:
        click.echo("No flows found in:")
        for d in flow_dirs():
            click.echo(f"  {d}")
        return
    width = max(len(f.name) for f in flows)
    for f in flows:
        click.echo(f"  {f.name:{width}}  {f.filepath}")


@flow.command()
@click.option(
    "--json", "as_json", is_flag=True, default=False, help="Print names, docs and config/output JSON schemas."
)
@processor_module_option
def processors(as_json, processor_modules):
    """List the registered processor types."""
    _import_modules(processor_modules)
    types = list_processor_types()
    if as_json:
        click.echo(json.dumps([cls.describe() for cls in types.values()], indent=2, default=str))
        return
    for name, cls in types.items():
        doc = (cls.__doc__ or "").strip().splitlines()
        click.echo(f"{name:20} {doc[0] if doc else ''}")


@flow.command()
@click.option("--json", "as_json", is_flag=True, default=False, help="Print types with schemas, and definitions.")
@processor_module_option
def services(as_json, processor_modules):
    """List the service types and the shared service definitions (~/.geenii/services, ./.geenii/services)."""
    from geenii.flow.service.base import load_shared_services, shared_service_files

    _import_modules(processor_modules)
    types = list_service_types()
    shared = load_shared_services()
    files = shared_service_files()
    if as_json:
        click.echo(
            json.dumps(
                {
                    "types": [cls.describe_type() for cls in types.values()],
                    "definitions": [
                        {"id": sid, "type": spec.type, "description": spec.description, "file": files.get(sid)}
                        for sid, spec in sorted(shared.items())
                    ],
                },
                indent=2,
                default=str,
            )
        )
        return
    click.echo("Service types:")
    for name, cls in types.items():
        doc = (cls.__doc__ or "").strip().splitlines()
        click.echo(f"  {name:16} {doc[0] if doc else ''}")
    click.echo("\nShared services:")
    if not shared:
        click.echo("  (none)")
    for sid, spec in sorted(shared.items()):
        click.echo(f"  {sid:16} {spec.type or '?':10} {files.get(sid, '')}")


# --- runs ---


def _get_run(store: RunStore, run_id: str) -> FlowSnapshot:
    try:
        return store.get(run_id)
    except FlowError as e:
        raise click.ClickException(str(e))


def _duration(snap: FlowSnapshot) -> float:
    end = snap.finished_at or snap.updated_at
    return (end - snap.started_at).total_seconds()


@flow.command()
@click.option("--flow", "flow_name", default=None, help="Only runs of this flow.")
@click.option(
    "--status",
    multiple=True,
    type=click.Choice(["queued", "running", "waiting", "success", "failed", "aborted", "cancelled"]),
    help="Only runs with this status (repeatable).",
)
@click.option("--limit", "-n", type=int, default=50, show_default=True, help="Show at most this many runs.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the runs as JSON.")
def runs(flow_name, status, limit, as_json):
    """List recorded runs, newest first."""
    items = _store().list(flow=flow_name, status=list(status) or None)[:limit]
    if as_json:
        click.echo(
            json.dumps(
                [
                    {
                        "run_id": s.context_id,
                        "flow": s.flow_name,
                        "status": s.status,
                        "started_at": s.started_at.isoformat(),
                        "finished_at": s.finished_at.isoformat() if s.finished_at else None,
                        "pending_interactions": [i.id for i in s.pending_interactions],
                    }
                    for s in items
                ],
                indent=2,
            )
        )
        return
    if not items:
        click.echo("No runs.")
        return
    for s in items:
        started = s.started_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        click.echo(f"  {s.context_id:32}  {s.flow_name or '?':20} {s.status:9} {started}  {_duration(s):8.2f}s")


@flow.command()
@click.argument("run_id")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the run snapshot as JSON.")
def show(run_id, as_json):
    """Show a run: status, steps, pending interactions and output."""
    snap = _get_run(_store(), run_id)
    if as_json:
        click.echo(snap.to_json())
        return
    started = snap.started_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    click.echo(f"Started {started}, {_duration(snap):.2f}s" + (f", from {snap.flow_path}" if snap.flow_path else ""))
    _print_snapshot_summary(snap)


@flow.command()
@click.argument("run_id")
@click.option("--width", type=int, default=40, show_default=True, help="Width of the timeline bars.")
def trace(run_id, width):
    """Print a timeline of a run from its event log: step attempts with their timing, interactions and warnings."""
    store = _store()
    _get_run(store, run_id)
    events = store.read_events(run_id)
    if not events:
        click.echo("No events.")
        return
    t0 = events[0].ts
    total = max((events[-1].ts - t0).total_seconds(), 1e-6)
    spans: list[dict] = []
    open_spans: dict[tuple[str, int | None], dict] = {}
    notes: list[tuple[float, str]] = []
    for e in events:
        offset = (e.ts - t0).total_seconds()
        if e.type == "step.started":
            span = {
                "step": e.step_id,
                "attempt": e.attempt,
                "start": offset,
                "end": None,
                "status": "running",
                "detail": "",
            }
            open_spans[(e.step_id, e.attempt)] = span
            spans.append(span)
        elif e.type == "step.finished":
            span = open_spans.pop((e.step_id, e.attempt), None)
            if span:
                span["end"] = offset
                span["status"] = e.data.get("status")
                span["detail"] = e.data.get("error") or e.data.get("cause") or e.data.get("waiting_for") or ""
        elif e.type == "step.skipped":
            spans.append(
                {
                    "step": e.step_id,
                    "attempt": None,
                    "start": offset,
                    "end": offset,
                    "status": "skipped",
                    "detail": e.data.get("cause", ""),
                }
            )
        elif e.type in ("run.started", "run.resumed", "run.waiting", "run.finished"):
            label = e.type.removeprefix("run.")
            if e.type == "run.finished":
                label += f" ({e.data.get('status')})"
            notes.append((offset, label))
        elif e.type == "run.warning":
            notes.append((offset, f"warning: {e.data.get('message')}"))
        elif e.type == "interaction.requested":
            notes.append((offset, f"[{e.step_id}] asks {e.data.get('id')}: {e.data.get('prompt')}"))
        elif e.type == "interaction.answered":
            notes.append((offset, f"[{e.step_id}] answered {e.data.get('id')}"))

    name_width = max([len(s["step"] or "") for s in spans] + [4])
    click.echo(f"Run {run_id}: {total:.3f}s\n")
    for s in spans:
        end = s["end"] if s["end"] is not None else (events[-1].ts - t0).total_seconds()
        a = int(s["start"] / total * width)
        b = max(int(end / total * width), a + 1)
        bar = " " * a + "█" * (b - a) + " " * (width - b)
        attempt = f"#{s['attempt']}" if s["attempt"] else "  "
        detail = f"  {s['detail']}" if s["detail"] else ""
        click.echo(f"  {s['step']:{name_width}} {attempt:>3} |{bar}| {end - s['start']:8.3f}s  {s['status']}{detail}")
    if notes:
        click.echo("")
        for offset, text in notes:
            click.echo(f"  {offset:8.3f}s  {text}")


@flow.command()
@click.argument("run_id")
@click.option("--follow", "-f", is_flag=True, default=False, help="Keep printing events until the run ends or waits.")
@click.option("--after", type=int, default=0, help="Only events after this sequence number.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the events as NDJSON.")
def logs(run_id, follow, after, as_json):
    """Print the events of a run."""
    store = _store()
    _get_run(store, run_id)
    events = store.follow_events(run_id, after_seq=after) if follow else store.read_events(run_id, after_seq=after)
    for event in events:
        if as_json:
            click.echo(event.to_json())
        else:
            ts = event.ts.astimezone().strftime("%H:%M:%S.%f")[:-3]
            data = "" if event.data is None else json.dumps(event.data, default=str)
            step = f" [{event.step_id}]" if event.step_id else ""
            click.echo(f"{event.seq:5} {ts} {event.type}{step} {data}".rstrip())


def _continue_run(store: RunStore, run_id: str, action, quiet: bool, as_json: bool):
    """Run a resume/answer in the foreground and print the summary"""
    try:
        action()
    except (FlowError, InvalidAnswer) as e:
        raise click.ClickException(str(e))
    snap = store.get(run_id)
    if as_json:
        click.echo(snap.to_json())
    elif not quiet or snap.status != "success":
        _print_snapshot_summary(snap)
    _exit_for(snap.status)


@flow.command()
@click.argument("run_id")
@click.argument("interaction_id")
@click.argument("value")
@click.option("--no-resume", is_flag=True, default=False, help="Only store the answer; don't resume the run.")
@click.option("--interactive/--no-interactive", default=None, help="Answer further interactions on the terminal.")
@click.option("--quiet", "-q", is_flag=True, default=False, help="Don't print step events.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the run snapshot as JSON.")
@processor_module_option
def answer(run_id, interaction_id, value, no_resume, interactive, quiet, as_json, processor_modules):
    """Answer an interaction of a waiting run, then resume the run (in this process).

    VALUE is parsed as JSON if possible (yes/no work for approvals). The run resumes once no
    interaction is pending.
    """
    from geenii.flow.runner import FlowRunner

    _import_modules(processor_modules)
    store = _store()
    _get_run(store, run_id)
    runner = FlowRunner(
        store, responder=_responder(interactive), on_event=None if quiet else _print_event, live_answers=False
    )
    result: dict = {}

    def action():
        result["outcome"] = runner.answer(run_id, interaction_id, _parse_value(value), resume=not no_resume)

    _continue_run(store, run_id, action, quiet or no_resume, as_json)


@flow.command()
@click.argument("run_id")
@click.option(
    "--force", is_flag=True, default=False, help="Resume even if the flow file changed since the run started."
)
@click.option("--keep-failed", is_flag=True, default=False, help="Don't re-run failed steps.")
@click.option("--interactive/--no-interactive", default=None, help="Answer interactions on the terminal.")
@click.option("--quiet", "-q", is_flag=True, default=False, help="Don't print step events.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the run snapshot as JSON.")
@processor_module_option
def resume(run_id, force, keep_failed, interactive, quiet, as_json, processor_modules):
    """Resume a waiting, failed or cancelled run (in this process): successful steps are kept, the others run.

    The flow is reloaded from its file when it still exists; if it changed since the run started,
    resuming is refused unless --force.
    """
    from geenii.flow.runner import FlowRunner

    _import_modules(processor_modules)
    store = _store()
    snap = _get_run(store, run_id)
    current = None
    if snap.flow_path and os.path.isfile(snap.flow_path):
        try:
            current = Flow.from_file(snap.flow_path)
        except FlowError as e:
            raise click.ClickException(f"Invalid flow file '{snap.flow_path}': {e}")
    runner = FlowRunner(
        store, responder=_responder(interactive), on_event=None if quiet else _print_event, live_answers=False
    )
    _continue_run(
        store,
        run_id,
        lambda: runner.resume(run_id, flow=current, force=force, rerun_failed=not keep_failed, reason="cli"),
        quiet,
        as_json,
    )


@flow.command()
@click.argument("run_id")
def cancel(run_id):
    """Cancel a run: a waiting run is marked cancelled; a running one (in another process) stops soon."""
    from geenii.flow.runner import FlowRunner

    store = _store()
    _get_run(store, run_id)
    try:
        outcome = FlowRunner(store).cancel(run_id)
    except FlowError as e:
        raise click.ClickException(str(e))
    click.echo(f"Run {run_id}: {outcome}")


@flow.command()
@click.option(
    "--older-than",
    default=None,
    metavar="DURATION",
    help="Delete finished runs that ended before this (e.g. 3d, 12h). Default: flow.run_retention_days (7d).",
)
def purge(older_than):
    """Delete finished runs (success, failed, aborted, cancelled). Waiting runs are kept."""
    store = _store()
    if older_than is None:
        removed = store.purge_expired()
    else:
        try:
            age = parse_duration(older_than)
        except ValueError as e:
            raise click.BadParameter(str(e), param_hint="--older-than")
        removed = store.purge(age if age > timedelta(0) else timedelta(0))
    click.echo(f"Deleted {len(removed)} run(s).")


@flow.command()
@click.option(
    "--reload",
    "reload_triggers",
    is_flag=True,
    default=False,
    help="Rescan the flows for triggers first (adds this project's flow dir).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the status as JSON.")
def runner(reload_triggers, as_json):
    """Show the daemon's flow runner: active and queued runs, and the cron and watch triggers."""
    from geenii.config import flow_dirs
    from geenii.daemon.client import DaemonClient

    client = DaemonClient()
    if not client.is_available():
        raise click.ClickException("The geenii daemon is not running (start it with `geenii daemon start`)")
    try:
        if reload_triggers:
            client.call("flow.reload_triggers", {"dirs": flow_dirs()})
        status = client.call("flow.status")
    except RuntimeError as e:
        raise click.ClickException(str(e))
    if as_json:
        click.echo(json.dumps(status, indent=2))
        return
    click.echo(f"Runs: {len(status['active'])} active, {len(status['queued'])} queued (max {status['max_concurrent']})")
    for r in status["active"]:
        click.echo(f"  running  {r['run_id']}")
    for r in status["queued"]:
        click.echo(f"  queued   {r['run_id']}")
    click.echo(f"\nTriggers ({len(status['triggers'])}):")
    for t in status["triggers"]:
        when = t["cron"] or ", ".join(t["watch"] or [])
        extra = f"  next {t['next_run']}" if t.get("next_run") else ""
        error = f"  error: {t['error']}" if t.get("error") else ""
        click.echo(f"  {t['flow']:20} {t['trigger']:12} {t['kind']:6} {when}{extra}{error}")
    click.echo(f"\nFlow dirs: {', '.join(status['flow_dirs'])}")

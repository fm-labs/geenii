"""
Flow routes: configure flows and shared services, run flows in the daemon, and read runs.

Configure (flow files in the user's and the project's flow dir):
    GET    /flows                         list, with the last run of each flow
    GET    /flows/{name}                  source text, version (ETag), definition, diagnostics
    PUT    /flows/{name}                  create/replace from source text or a definition (If-Match: version)
    DELETE /flows/{name}
    POST   /flows/validate                validate source text or a definition without saving
    GET    /flows/{name}/graph            Mermaid or DOT
    GET    /flow-processors               processor types with config/output JSON schemas
    GET    /flow-services                 service types and the shared service definitions (with the flows
                                          using them and whether their secrets are set)
    GET/PUT/DELETE /flow-services/{id}    a shared service definition

Run (runs execute in the daemon; their state and events are read from the run store):
    POST   /flows/{name}/runs             start -> {run_id}; with Accept: application/x-ndjson or
                                          text/event-stream the events are streamed right away
    POST   /flows/{name}/trigger          webhook trigger (X-Geenii-Token header or ?token=)
    GET    /flow-runs                     list (?flow=&status=&limit=)
    GET    /flow-runs/{id}                snapshot
    GET    /flow-runs/{id}/steps/{step}   one step: result, resolved config, events
    GET    /flow-runs/{id}/events         events after ?after= (or Last-Event-ID), NDJSON or SSE
    POST   /flow-runs/{id}/interactions/{iid}   answer (resumes a waiting run); can stream like start
    POST   /flow-runs/{id}/cancel
    POST   /flow-runs/{id}/resume
    DELETE /flow-runs/{id}
    GET    /flow-runner                   the daemon's flow runner: active and queued runs, triggers
    POST   /flow-runner/reload-triggers   rescan flows (adds the project flow dir) for cron/watch triggers
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pydantic
import yaml
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, Security
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from geenii.daemon.client import DaemonClient
from geenii.flow import list_processor_types, list_service_types
from geenii.flow.errors import FlowDefinitionError, FlowError
from geenii.flow.flow import Diagnostic, Flow, FlowSnapshot
from geenii.flow.runner import FlowRunner
from geenii.flow.service.base import SERVICE_FILE_SUFFIXES, ServiceSpec, load_service_file
from geenii.flow.store import RunNotFound, RunStore
from geenii.flows import FlowRegistry, FlowSpec
from geenii.server.daemon_helper import daemon_call, dep_daemon_client
from geenii.server.security import User, dep_current_user

router = APIRouter(tags=["flows"])

NDJSON = "application/x-ndjson"
SSE = "text/event-stream"
_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


# --- dependencies (overridden in tests) ---


def dep_flow_dirs() -> list[str]:
    """[user flow dir, project flow dir] (one entry if they are the same)"""
    from geenii.config import flow_dirs

    return flow_dirs()


def dep_service_dirs() -> list[str]:
    from geenii.config import flow_service_dirs

    return flow_service_dirs()


def dep_flow_user(user: User | None = Security(dep_current_user)) -> str:
    from geenii.flow.store import DEFAULT_USER

    return user.username if user else DEFAULT_USER


def dep_run_store(user: str = Depends(dep_flow_user)) -> RunStore:
    return RunStore(user=user)


# --- models ---


class FlowSource(pydantic.BaseModel):
    """A flow (or service) as source text, or as a definition (written as YAML)"""

    text: str | None = None
    format: Literal["yaml", "json", "toml"] | None = None
    definition: dict[str, Any] | None = None

    @pydantic.model_validator(mode="after")
    def _one_of(self):
        if (self.text is None) == (self.definition is None):
            raise ValueError("send either `text` or `definition`")
        return self


class FlowValidateRequest(FlowSource):
    name: str | None = None


class RunRequest(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    input: Any = None
    vars: dict[str, Any] = {}
    env: dict[str, str] = {}
    breakpoints: list[str] = []
    max_workers: int | None = pydantic.Field(None, ge=1)
    run_id: str | None = None


class AnswerRequest(pydantic.BaseModel):
    answer: Any = None
    resume: bool = True


class ResumeRequest(pydantic.BaseModel):
    force: bool = False
    keep_failed: bool = False


# --- helpers ---


def _check_name(name: str, what: str = "flow") -> str:
    if not _NAME.match(name):
        raise HTTPException(400, f"Invalid {what} name '{name}'")
    return name


def _registry(dirs: list[str]) -> FlowRegistry:
    registry = FlowRegistry()
    for d in dirs:
        registry.load_all_from_dir(d)
    return registry


def _find_flow(name: str, dirs: list[str]) -> FlowSpec:
    spec = _registry(dirs).get(_check_name(name))
    if spec is None:
        raise HTTPException(404, f"Flow '{name}' not found")
    return spec


def _version(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _source_kind(path: str, dirs: list[str]) -> str:
    parent = str(Path(path).parent.resolve())
    if len(dirs) > 1 and parent == str(Path(dirs[-1]).resolve()):
        return "project"
    return "user"


def _parse_source(source: FlowSource, default_format: str = "yaml") -> tuple[str, str, Any]:
    """(text, format, parsed data) of a FlowSource; raises FlowDefinitionError for syntax errors"""
    if source.definition is not None:
        fmt = source.format or default_format
        data = source.definition
        if fmt == "json":
            text = json.dumps(data, indent=2) + "\n"
        elif fmt == "toml":
            import tomli_w

            text = tomli_w.dumps(data)
        else:
            text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        return text, fmt, data
    fmt = source.format or default_format
    return source.text, fmt, Flow.parse_text(source.text, fmt)


class DiagnosticsError(Exception):
    """A Problem response with the definition's diagnostics (HTTPException details must be strings)"""

    def __init__(self, status: int, message: str, diagnostics: list[Diagnostic]):
        super().__init__(message)
        self.status = status
        self.message = message
        self.diagnostics = diagnostics

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status,
            content={
                "error": self.message,
                "status": self.status,
                "detail": self.message,
                "diagnostics": [d.model_dump() for d in self.diagnostics],
            },
        )


def _load_definition(text: str, fmt: str, name: str) -> tuple[Flow, dict]:
    data = Flow.parse_text(text, fmt)
    flow = Flow.from_dict(data, default_name=name)
    return flow, data


def _flow_info(spec: FlowSpec, dirs: list[str], last_runs: dict[str, FlowSnapshot]) -> dict:
    info: dict[str, Any] = {
        "name": spec.name,
        "path": spec.filepath,
        "source": _source_kind(spec.filepath, dirs),
        "format": Flow.file_format(spec.filepath),
        "description": None,
        "steps": None,
        "triggers": [],
        "error": None,
        "last_run": None,
    }
    try:
        flow = Flow.from_file(spec.filepath)
        info.update(
            description=flow.description,
            title=flow.name,
            steps=len(flow.steps),
            triggers=[t.kind for t in flow.triggers if t.enabled],
        )
    except Exception as e:
        info["error"] = str(e)
    run = last_runs.get(spec.name)
    if run is not None:
        info["last_run"] = _run_summary(run)
    return info


def _run_summary(snap: FlowSnapshot) -> dict:
    duration = None
    if snap.finished_at:
        duration = (snap.finished_at - snap.started_at).total_seconds()
    return {
        "run_id": snap.context_id,
        "flow": snap.flow_name,
        "status": snap.status,
        "started_at": snap.started_at,
        "updated_at": snap.updated_at,
        "finished_at": snap.finished_at,
        "duration": duration,
        "error": snap.error,
        "pending_interactions": [i.id for i in snap.pending_interactions] if snap.status == "waiting" else [],
        "parent_run_id": snap.parent_run_id,
        "trigger": snap.trigger,
        "flow_path": snap.flow_path,
    }


def _get_run(store: RunStore, run_id: str) -> FlowSnapshot:
    try:
        return store.get(run_id)
    except RunNotFound:
        raise HTTPException(404, f"Run '{run_id}' not found") from None
    except FlowError as e:
        raise HTTPException(400, str(e)) from None


def _wants_stream(request: Request) -> str | None:
    accept = request.headers.get("accept", "")
    if SSE in accept:
        return SSE
    if NDJSON in accept:
        return NDJSON
    return None


def _event_lines(store: RunStore, run_id: str, after: int, media: str, follow: bool = True) -> Iterator[str]:
    events = store.follow_events(run_id, after) if follow else iter(store.read_events(run_id, after))
    for event in events:
        if media == SSE:
            yield f"id: {event.seq}\nevent: {event.type}\ndata: {event.to_json()}\n\n"
        else:
            yield event.to_json() + "\n"


def _stream(store: RunStore, run_id: str, after: int, media: str) -> StreamingResponse:
    headers = {"Cache-Control": "no-cache", "X-Run-Id": run_id}
    return StreamingResponse(_event_lines(store, run_id, after, media), media_type=media, headers=headers)


def _shared_services(dirs: list[str]) -> dict[str, dict]:
    from geenii.flow.service.base import load_shared_services

    return {k: v.model_dump(by_alias=True, exclude_defaults=True) for k, v in load_shared_services(dirs).items()}


def _atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


# --- configure ---


@router.get("/flows")
def list_flows(dirs: list[str] = Depends(dep_flow_dirs), store: RunStore = Depends(dep_run_store)) -> list[dict]:
    """The flows of the user and the project (the project's win), each with its last run"""
    last_runs: dict[str, FlowSnapshot] = {}
    for snap in store.list():  # newest first
        if snap.flow_name and snap.flow_name not in last_runs:
            last_runs[snap.flow_name] = snap
    return [_flow_info(spec, dirs, last_runs) for spec in _registry(dirs).unique()]


@router.post("/flows/validate")
def validate_flow(request: FlowValidateRequest, service_dirs: list[str] = Depends(dep_service_dirs)) -> dict:
    """Validate a flow without saving it. Syntax and structure errors are diagnostics too."""
    from geenii.flow.service.base import load_shared_services

    try:
        text, fmt, data = _parse_source(request)
        flow = Flow.from_dict(data, default_name=request.name or "flow")
    except FlowDefinitionError as e:
        diags = e.diagnostics or [Diagnostic(severity="error", message=str(e))]
        return {"valid": False, "diagnostics": [d.model_dump() for d in diags], "order": []}
    except FlowError as e:
        return {"valid": False, "diagnostics": [Diagnostic(severity="error", message=str(e)).model_dump()], "order": []}
    diags = flow.validate(load_shared_services(service_dirs))
    try:
        order = [s.id for s in flow.execution_order()]
    except FlowError:
        order = []
    return {
        "valid": not any(d.severity == "error" for d in diags),
        "diagnostics": [d.model_dump() for d in diags],
        "order": order,
    }


@router.get("/flows/{name}")
def get_flow(
    name: str,
    response: Response,
    dirs: list[str] = Depends(dep_flow_dirs),
    service_dirs: list[str] = Depends(dep_service_dirs),
) -> dict:
    """The flow's source text with its version (also the ETag), the parsed definition and diagnostics"""
    from geenii.flow.service.base import load_shared_services

    spec = _find_flow(name, dirs)
    text = Path(spec.filepath).read_text()
    version = _version(text)
    response.headers["ETag"] = f'"{version}"'
    fmt = Flow.file_format(spec.filepath)
    result: dict[str, Any] = {
        "name": spec.name,
        "path": spec.filepath,
        "source": _source_kind(spec.filepath, dirs),
        "format": fmt,
        "text": text,
        "version": version,
        "definition": None,
        "diagnostics": [],
        "order": [],
    }
    try:
        flow, data = _load_definition(text, fmt, spec.name)
        result["definition"] = data
        result["diagnostics"] = [d.model_dump() for d in flow.validate(load_shared_services(service_dirs))]
        result["order"] = [s.id for s in flow.execution_order()]
    except FlowDefinitionError as e:
        result["diagnostics"] = [
            d.model_dump() for d in (e.diagnostics or [Diagnostic(severity="error", message=str(e))])
        ]
    except FlowError as e:
        result["diagnostics"] = [Diagnostic(severity="error", message=str(e)).model_dump()]
    return result


@router.put("/flows/{name}")
def save_flow(
    name: str,
    source: FlowSource,
    response: Response,
    if_match: str | None = Header(None),
    dirs: list[str] = Depends(dep_flow_dirs),
    service_dirs: list[str] = Depends(dep_service_dirs),
) -> dict:
    """
    Create or replace a flow. It is written to the user flow dir, unless the project flow dir has a
    flow with that name, which is then replaced in place. With If-Match, the flow must still have that
    version (else 412). Syntax and structure errors are refused (422); other diagnostics are returned.
    """
    _check_name(name)
    existing = _registry(dirs).get(name)
    if existing is not None:
        path = Path(existing.filepath)
        current = _version(path.read_text())
        if if_match is not None and if_match.strip('"') not in ("*", current):
            raise HTTPException(412, f"Flow '{name}' changed (version {current})")
    else:
        if if_match is not None and if_match.strip('"') != "*":
            raise HTTPException(412, f"Flow '{name}' does not exist")
        fmt = source.format or "yaml"
        path = Path(dirs[0]) / f"{name}.{'yaml' if fmt == 'yaml' else fmt}"
    fmt = Flow.file_format(path)
    if source.format is not None and source.format != fmt:
        raise HTTPException(400, f"The flow file is {fmt}, not {source.format}")
    try:
        text, _, data = _parse_source(source.model_copy(update={"format": fmt}), fmt)
        if isinstance(data, dict) and data.get("name") not in (None, name):
            raise FlowDefinitionError(
                f"The name '{data.get('name')}' differs from '{name}'",
                [Diagnostic(severity="error", message="The name differs from the file name", path="name")],
            )
        Flow.from_dict(data, default_name=name)
    except FlowDefinitionError as e:
        return DiagnosticsError(422, str(e), e.diagnostics or [Diagnostic(severity="error", message=str(e))]).response()
    except FlowError as e:
        return DiagnosticsError(422, str(e), [Diagnostic(severity="error", message=str(e))]).response()
    _atomic_write(path, text)
    if existing is None:
        response.status_code = 201
    return get_flow(name, response, dirs, service_dirs)


@router.delete("/flows/{name}", status_code=204)
def delete_flow(name: str, dirs: list[str] = Depends(dep_flow_dirs)):
    spec = _find_flow(name, dirs)
    Path(spec.filepath).unlink()
    return Response(status_code=204)


@router.get("/flows/{name}/graph")
def flow_graph(
    name: str,
    format: Literal["mermaid", "dot"] = "mermaid",
    direction: Literal["LR", "TB", "RL", "BT"] = "LR",
    dirs: list[str] = Depends(dep_flow_dirs),
):
    spec = _find_flow(name, dirs)
    try:
        flow = Flow.from_file(spec.filepath)
        text = flow.to_mermaid(direction) if format == "mermaid" else flow.to_dot(direction)
    except FlowError as e:
        raise HTTPException(422, str(e)) from None
    return PlainTextResponse(text, media_type="text/vnd.graphviz" if format == "dot" else "text/plain")


@router.get("/flow-processors")
def flow_processors() -> list[dict]:
    return [cls.describe() for cls in list_processor_types().values()]


def _service_users(dirs: list[str]) -> dict[str, list[str]]:
    """service id -> names of the flows that use it (declared, or named by a step)"""
    users: dict[str, list[str]] = {}
    for spec in _registry(dirs).unique():
        try:
            flow = Flow.from_file(spec.filepath)
        except Exception:
            continue
        ids = set(flow.services)
        for step in flow.steps:
            ids.update(flow.step_service_ids(step))
        for service_id in ids:
            users.setdefault(service_id, []).append(spec.name)
    return users


def _secret_status(spec: ServiceSpec) -> dict[str, bool]:
    """Whether each secret the service declares is set, in the server's environment (values are never sent)"""
    from geenii.flow.secrets import get_secret_provider

    status = {}
    for name, decl in spec.secrets.items():
        try:
            status[name] = bool(get_secret_provider(decl.from_).get(name, decl, dict(os.environ)))
        except Exception:
            status[name] = False
    return status


@router.get("/flow-services")
def flow_services(
    service_dirs: list[str] = Depends(dep_service_dirs), dirs: list[str] = Depends(dep_flow_dirs)
) -> dict:
    """Service types, and the shared definitions with the flows that use them and their secrets' state"""
    from geenii.flow.service.base import shared_service_files

    users = _service_users(dirs)
    definitions = []
    for service_id, path in sorted(shared_service_files(service_dirs).items()):
        entry: dict[str, Any] = {
            "id": service_id,
            "path": path,
            "source": _source_kind(path, service_dirs),
            "used_by": sorted(users.get(service_id, [])),
            "secrets": {},
        }
        try:
            spec = load_service_file(path)
            entry.update(type=spec.type, description=spec.description, error=None, secrets=_secret_status(spec))
        except Exception as e:
            entry.update(type=None, description=None, error=str(e))
        definitions.append(entry)
    return {"types": [cls.describe_type() for cls in list_service_types().values()], "definitions": definitions}


def _service_file(service_id: str, service_dirs: list[str]) -> Path | None:
    from geenii.flow.service.base import shared_service_files

    path = shared_service_files(service_dirs).get(_check_name(service_id, "service"))
    return Path(path) if path else None


@router.get("/flow-services/{service_id}")
def get_flow_service(service_id: str, response: Response, service_dirs: list[str] = Depends(dep_service_dirs)) -> dict:
    path = _service_file(service_id, service_dirs)
    if path is None:
        raise HTTPException(404, f"Service '{service_id}' not found")
    text = path.read_text()
    version = _version(text)
    response.headers["ETag"] = f'"{version}"'
    result: dict[str, Any] = {
        "id": service_id,
        "path": str(path),
        "source": _source_kind(str(path), service_dirs),
        "text": text,
        "version": version,
        "definition": None,
        "error": None,
        "secrets": {},
    }
    try:
        spec = load_service_file(path)
        result["definition"] = spec.model_dump(by_alias=True, exclude_defaults=True)
        result["secrets"] = _secret_status(spec)
    except Exception as e:
        result["error"] = str(e)
    return result


@router.put("/flow-services/{service_id}")
def save_flow_service(
    service_id: str,
    source: FlowSource,
    response: Response,
    if_match: str | None = Header(None),
    service_dirs: list[str] = Depends(dep_service_dirs),
) -> dict:
    """Create or replace a shared service definition (user service dir, unless the project has it)"""
    from geenii.flow.service.base import get_service_class

    path = _service_file(service_id, service_dirs)
    created = path is None
    if path is not None:
        current = _version(path.read_text())
        if if_match is not None and if_match.strip('"') not in ("*", current):
            raise HTTPException(412, f"Service '{service_id}' changed (version {current})")
    else:
        fmt = source.format or "yaml"
        path = Path(service_dirs[0]) / f"{service_id}.{'yaml' if fmt == 'yaml' else fmt}"
    fmt = Flow.file_format(path) if path.suffix.lower() in SERVICE_FILE_SUFFIXES else "yaml"
    try:
        text, _, data = _parse_source(source.model_copy(update={"format": fmt}), fmt)
        spec = ServiceSpec.model_validate(data or {})
        if not spec.type:
            raise ValueError("a shared service needs a type")
        get_service_class(spec.type)
    except (FlowError, ValueError, pydantic.ValidationError) as e:
        raise HTTPException(422, str(e)) from None
    _atomic_write(path, text)
    if created:
        response.status_code = 201
    return get_flow_service(service_id, response, service_dirs)


@router.delete("/flow-services/{service_id}", status_code=204)
def delete_flow_service(service_id: str, service_dirs: list[str] = Depends(dep_service_dirs)):
    path = _service_file(service_id, service_dirs)
    if path is None:
        raise HTTPException(404, f"Service '{service_id}' not found")
    path.unlink()
    return Response(status_code=204)


# --- run ---


def _start(
    client: DaemonClient,
    flow: Flow,
    path: str,
    user: str,
    service_dirs: list[str],
    run: RunRequest,
    trigger: dict | None = None,
) -> dict:
    params = {
        "user": user,
        "definition": flow.to_dict(),
        "flow_path": path,
        "input": run.input,
        "vars": run.vars,
        "env": run.env,
        "breakpoints": run.breakpoints,
        "max_workers": run.max_workers,
        "run_id": run.run_id,
        "shared_services": _shared_services(service_dirs),
        "trigger": trigger,
    }
    return daemon_call(client, "flow.start", params)


def _load_runnable(name: str, dirs: list[str]) -> tuple[Flow, str]:
    spec = _find_flow(name, dirs)
    try:
        return Flow.from_file(spec.filepath), spec.filepath
    except FlowError as e:
        raise HTTPException(422, f"The flow is invalid: {e}") from None


@router.post("/flows/{name}/runs", status_code=201)
def start_run(
    name: str,
    run: RunRequest,
    request: Request,
    dirs: list[str] = Depends(dep_flow_dirs),
    service_dirs: list[str] = Depends(dep_service_dirs),
    user: str = Depends(dep_flow_user),
    store: RunStore = Depends(dep_run_store),
    client: DaemonClient = Depends(dep_daemon_client),
):
    """Start a run in the daemon. With a streaming Accept header the run's events are streamed."""
    flow, path = _load_runnable(name, dirs)
    result = _start(client, flow, path, user, service_dirs, run)
    media = _wants_stream(request)
    if media:
        return _stream(store, result["run_id"], 0, media)
    return JSONResponse(result, status_code=201)


@router.post("/flows/{name}/trigger", status_code=201)
async def webhook_trigger(
    name: str,
    request: Request,
    token: str | None = Query(None),
    x_geenii_token: str | None = Header(None),
    dirs: list[str] = Depends(dep_flow_dirs),
    service_dirs: list[str] = Depends(dep_service_dirs),
    user: str = Depends(dep_flow_user),
    client: DaemonClient = Depends(dep_daemon_client),
):
    """
    Start a flow through one of its webhook triggers. The JSON body (if any) is the input, unless the
    trigger sets one. A trigger with a secret needs that secret's value as token.
    """
    from starlette.concurrency import run_in_threadpool

    from geenii.flow.secrets import get_secret_provider

    flow, path = _load_runnable(name, dirs)
    hooks = [(i, t) for i, t in enumerate(flow.triggers) if t.enabled and t.webhook]
    if not hooks:
        raise HTTPException(404, f"Flow '{name}' has no webhook trigger")
    given = x_geenii_token or token
    chosen = None
    for i, t in hooks:
        if t.secret is None:
            chosen = (i, t)
            break
        spec = flow.secrets.get(t.secret)
        expected = get_secret_provider(spec.from_).get(t.secret, spec, dict(os.environ)) if spec else None
        if expected and given and hmac.compare_digest(expected.encode(), given.encode()):
            chosen = (i, t)
            break
    if chosen is None:
        raise HTTPException(403, "Invalid or missing token")
    index, trigger = chosen
    body = await request.body()
    payload = None
    if body:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = body.decode(errors="replace")
    run = RunRequest(input=trigger.input if trigger.input is not None else payload, vars=trigger.vars, env=trigger.env)
    result = await run_in_threadpool(
        _start, client, flow, path, user, service_dirs, run, {"type": "webhook", "id": trigger.name(index)}
    )
    return JSONResponse(result, status_code=201)


@router.get("/flow-runs")
def list_runs(
    flow: str | None = None,
    status: list[str] | None = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    parent: str | None = None,
    store: RunStore = Depends(dep_run_store),
) -> list[dict]:
    runs = store.list(flow=flow, status=status)
    if parent is not None:
        runs = [r for r in runs if r.parent_run_id == parent]
    return [_run_summary(r) for r in runs[:limit]]


@router.get("/flow-runs/{run_id}")
def get_run(run_id: str, store: RunStore = Depends(dep_run_store)) -> dict:
    return _get_run(store, run_id).model_dump(mode="json", fallback=str)


@router.get("/flow-runs/{run_id}/steps/{step_id}")
def get_run_step(run_id: str, step_id: str, store: RunStore = Depends(dep_run_store)) -> dict:
    """One step of a run: its result, the resolved config it started with (last attempt) and its events"""
    snap = _get_run(store, run_id)
    flow_step = next((s for s in snap.flow.get("steps", []) if s.get("id") == step_id), None)
    if flow_step is None:
        raise HTTPException(404, f"Run '{run_id}' has no step '{step_id}'")
    events = [e for e in store.read_events(run_id) if e.step_id == step_id]
    started = [e for e in events if e.type == "step.started"]
    result = snap.get(step_id)
    status = result.status if result else ("running" if step_id in snap.running else "pending")
    return {
        "step_id": step_id,
        "spec": flow_step,
        "status": status,
        "result": result.model_dump(mode="json", fallback=str) if result else None,
        "config": (started[-1].data or {}).get("config") if started else None,
        "attempts": snap.attempts.get(step_id, 0),
        "events": [e.model_dump(mode="json", fallback=str) for e in events],
    }


@router.get("/flow-runs/{run_id}/events")
def run_events(
    run_id: str,
    request: Request,
    after: int = Query(0, ge=0),
    follow: bool = True,
    last_event_id: str | None = Header(None),
    store: RunStore = Depends(dep_run_store),
):
    """
    The run's events after `after` (or the Last-Event-ID header), as NDJSON, or SSE with
    Accept: text/event-stream. With follow (default), the stream stays open until the run
    finishes or waits.
    """
    _get_run(store, run_id)
    if last_event_id and last_event_id.isdigit():
        after = max(after, int(last_event_id))
    media = _wants_stream(request) or NDJSON
    headers = {"Cache-Control": "no-cache"}
    return StreamingResponse(_event_lines(store, run_id, after, media, follow), media_type=media, headers=headers)


@router.post("/flow-runs/{run_id}/interactions/{interaction_id}")
def answer_interaction(
    run_id: str,
    interaction_id: str,
    body: AnswerRequest,
    request: Request,
    user: str = Depends(dep_flow_user),
    store: RunStore = Depends(dep_run_store),
    client: DaemonClient = Depends(dep_daemon_client),
):
    """Answer an interaction. A waiting run resumes (in the daemon) once nothing is pending."""
    _get_run(store, run_id)
    after = store.last_seq(run_id)
    result = daemon_call(
        client,
        "flow.answer",
        {
            "user": user,
            "run_id": run_id,
            "interaction_id": interaction_id,
            "answer": body.answer,
            "resume": body.resume,
        },
        not_found=f"Run '{run_id}' not found",
    )
    media = _wants_stream(request)
    if media and result.get("result") in ("resumed", "delivered"):
        return _stream(store, run_id, after, media)
    return result


@router.post("/flow-runs/{run_id}/cancel")
def cancel_run(
    run_id: str,
    user: str = Depends(dep_flow_user),
    store: RunStore = Depends(dep_run_store),
    client: DaemonClient = Depends(dep_daemon_client),
) -> dict:
    """Cancel a run (of the daemon, or of another process through a cancel request, or a waiting one)"""
    _get_run(store, run_id)
    if client.is_available():
        return daemon_call(client, "flow.cancel", {"user": user, "run_id": run_id})
    try:
        return {"run_id": run_id, "result": FlowRunner(store).cancel(run_id)}
    except FlowError as e:
        raise HTTPException(409, str(e)) from None


@router.post("/flow-runs/{run_id}/resume")
def resume_run(
    run_id: str,
    body: ResumeRequest,
    request: Request,
    user: str = Depends(dep_flow_user),
    store: RunStore = Depends(dep_run_store),
    client: DaemonClient = Depends(dep_daemon_client),
):
    """
    Continue a waiting, failed or cancelled run in the daemon: successful steps are kept. The flow is
    re-read from its file; if it changed since the run started, resuming needs `force`.
    """
    snap = _get_run(store, run_id)
    after = store.last_seq(run_id)
    definition = None
    if snap.flow_path and os.path.isfile(snap.flow_path):
        try:
            definition = Flow.from_file(snap.flow_path).to_dict()
        except FlowError as e:
            raise HTTPException(422, f"The flow file is invalid: {e}") from None
    result = daemon_call(
        client,
        "flow.resume",
        {
            "user": user,
            "run_id": run_id,
            "definition": definition,
            "force": body.force,
            "rerun_failed": not body.keep_failed,
        },
    )
    media = _wants_stream(request)
    if media:
        return _stream(store, run_id, after, media)
    return result


@router.delete("/flow-runs/{run_id}", status_code=204)
def delete_run(run_id: str, store: RunStore = Depends(dep_run_store)):
    from geenii.flow.store import _pid_alive

    snap = _get_run(store, run_id)
    if snap.status in ("running", "queued") and _pid_alive(snap.pid):
        raise HTTPException(409, f"Run '{run_id}' is {snap.status}; cancel it first")
    store.delete(run_id)
    return Response(status_code=204)


@router.get("/flow-runner")
def flow_runner_status(client: DaemonClient = Depends(dep_daemon_client)) -> dict:
    return daemon_call(client, "flow.status")


@router.post("/flow-runner/reload-triggers")
def reload_triggers(
    dirs: list[str] = Depends(dep_flow_dirs), client: DaemonClient = Depends(dep_daemon_client)
) -> list:
    """Rescan the flows for cron and watch triggers; the project flow dir is added to the daemon's dirs"""
    return daemon_call(client, "flow.reload_triggers", {"dirs": [str(Path(d).resolve()) for d in dirs]})

"""Tests for the flow routes (configure flows and services, run flows through a daemon stand-in)."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from geenii.daemon.host import ProcessHost
from geenii.flow.daemon import FlowRunnerService
from geenii.flow.store import RunStore
from geenii.server import daemon_helper, flow_routes
from geenii.server.server import app

API = "/api/v1"


class HostDaemonClient:
    """A DaemonClient that calls the flow.* methods of a ProcessHost directly (no socket)"""

    socket_path = "/tmp/fake.sock"

    def __init__(self, host: ProcessHost, available: bool = True):
        self.host = host
        self.available = available

    def is_available(self):
        return self.available

    def call(self, method, params=None):
        try:
            return asyncio.run(self.host.methods[method]({**(params or {}), "actor": "test"}))
        except Exception as e:
            raise RuntimeError(f"{type(e).__name__}: {e}") from None


@pytest.fixture
def env(tmp_path, monkeypatch):
    user_dir, project_dir = tmp_path / "user-flows", tmp_path / "project-flows"
    user_dir.mkdir()
    project_dir.mkdir()
    service_dirs = [tmp_path / "user-services", tmp_path / "project-services"]
    for d in service_dirs:
        d.mkdir()
    runs = tmp_path / "runs"
    service = FlowRunnerService(runs, flow_dirs=[str(user_dir)], triggers=False)
    host = ProcessHost(flows=service)
    client = HostDaemonClient(host)
    store = RunStore(runs)
    app.dependency_overrides[flow_routes.dep_flow_dirs] = lambda: [str(user_dir), str(project_dir)]
    app.dependency_overrides[flow_routes.dep_service_dirs] = lambda: [str(d) for d in service_dirs]
    app.dependency_overrides[flow_routes.dep_run_store] = lambda: store
    app.dependency_overrides[daemon_helper.dep_daemon_client] = lambda: client
    try:
        yield {
            "http": TestClient(app),
            "user_dir": user_dir,
            "project_dir": project_dir,
            "service_dirs": service_dirs,
            "store": store,
            "service": service,
            "daemon": client,
        }
    finally:
        service.stop(timeout=2)
        app.dependency_overrides.clear()


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


HELLO = """# a comment that must survive
name: hello
steps:
  - id: a
    processor: echo
    config: {message: "hi ${input}"}
"""


def test_flow_crud_with_versions(env):
    http = env["http"]
    assert http.get(f"{API}/flows").json() == []
    r = http.put(f"{API}/flows/hello", json={"text": HELLO})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["source"] == "user" and body["text"] == HELLO
    assert (env["user_dir"] / "hello.yaml").read_text() == HELLO
    version = body["version"]
    assert r.headers["etag"] == f'"{version}"'

    got = http.get(f"{API}/flows/hello").json()
    assert got["definition"]["steps"][0]["id"] == "a" and got["order"] == ["a"] and got["diagnostics"] == []

    changed = HELLO.replace("hi", "hello")
    assert http.put(f"{API}/flows/hello", json={"text": changed}, headers={"If-Match": "stale"}).status_code == 412
    r = http.put(f"{API}/flows/hello", json={"text": changed}, headers={"If-Match": version})
    assert r.status_code == 200 and "# a comment" in r.json()["text"]

    bad = http.put(f"{API}/flows/hello", json={"text": "name: hello\nsteps: [{id: a}]\n"})
    assert bad.status_code == 422 and bad.json()["diagnostics"]
    assert http.put(f"{API}/flows/other", json={"text": HELLO}).status_code == 422  # name differs

    # a definition is written as YAML; unknown processors are saved but reported
    r = http.put(f"{API}/flows/draft", json={"definition": {"steps": [{"id": "x", "processor": "nope"}]}})
    assert r.status_code == 201
    assert any(d["severity"] == "error" for d in r.json()["diagnostics"])

    flows = http.get(f"{API}/flows").json()
    assert [f["name"] for f in flows] == ["draft", "hello"]
    assert http.delete(f"{API}/flows/draft").status_code == 204
    assert http.get(f"{API}/flows/draft").status_code == 404
    assert http.get(f"{API}/flows/..%2Fx").status_code in (400, 404)


def test_project_flow_is_replaced_in_place(env):
    (env["project_dir"] / "proj.json").write_text(json.dumps({"name": "proj", "steps": []}))
    r = env["http"].put(
        f"{API}/flows/proj", json={"definition": {"name": "proj", "steps": [{"id": "a", "processor": "echo"}]}}
    )
    assert r.status_code == 200 and r.json()["source"] == "project"
    assert json.loads((env["project_dir"] / "proj.json").read_text())["steps"][0]["id"] == "a"
    assert not (env["user_dir"] / "proj.yaml").exists()


def test_validate_graph_processors_services(env):
    http = env["http"]
    r = http.post(f"{API}/flows/validate", json={"text": "name: x\nsteps: [{id: a, processor: echo, when: 'open(1)'}]"})
    assert r.json()["valid"] is False and r.json()["diagnostics"][0]["path"] == "steps.0.when"
    r = http.post(f"{API}/flows/validate", json={"text": "steps: [{id: a, procesor: echo}]"})
    assert r.json()["valid"] is False
    assert http.post(f"{API}/flows/validate", json={"text": "name: [", "format": "yaml"}).json()["valid"] is False

    http.put(f"{API}/flows/hello", json={"text": HELLO})
    assert "flowchart LR" in http.get(f"{API}/flows/hello/graph").text
    assert "digraph" in http.get(f"{API}/flows/hello/graph", params={"format": "dot"}).text

    processors = {p["name"]: p for p in http.get(f"{API}/flow-processors").json()}
    assert {"llm", "agent", "tool", "mcp_tool", "mcp_resource", "transform", "write_file", "flow"} <= set(processors)
    assert processors["llm"]["config_schema"]["properties"]["json_schema"]

    assert http.put(f"{API}/flow-services/gh", json={"text": "type: nope\n"}).status_code == 422
    gh = {
        "type": "github",
        "config": {"token": "${secrets.GH_TEST_UNSET_TOKEN}"},
        "secrets": {"GH_TEST_UNSET_TOKEN": {}},
    }
    r = http.put(f"{API}/flow-services/gh", json={"definition": gh})
    assert r.status_code == 201 and r.json()["definition"]["type"] == "github"
    assert r.json()["secrets"] == {"GH_TEST_UNSET_TOKEN": False}
    http.put(
        f"{API}/flows/uses_gh",
        json={"text": "steps: [{id: a, processor: service_call, config: {service: gh, method: get_repo}}]\n"},
    )
    services = http.get(f"{API}/flow-services").json()
    assert "mcp" in {t["name"] for t in services["types"]}
    assert [d["id"] for d in services["definitions"]] == ["gh"]
    assert services["definitions"][0]["used_by"] == ["uses_gh"]
    assert services["definitions"][0]["secrets"] == {"GH_TEST_UNSET_TOKEN": False}
    assert http.delete(f"{API}/flow-services/gh").status_code == 204
    assert http.get(f"{API}/flow-services/gh").status_code == 404


def test_start_run_and_read_it(env):
    http, store = env["http"], env["store"]
    http.put(f"{API}/flows/hello", json={"text": HELLO})
    r = http.post(f"{API}/flows/hello/runs", json={"input": "there", "run_id": "r1"})
    assert r.status_code == 201 and r.json() == {"run_id": "r1", "status": "running"}
    assert _wait_for(lambda: store.get("r1").status == "success")

    run = http.get(f"{API}/flow-runs/r1").json()
    assert run["output"] == {"message": "hi there"} and run["flow_path"].endswith("hello.yaml")
    runs = http.get(f"{API}/flow-runs", params={"flow": "hello"}).json()
    assert runs[0]["run_id"] == "r1" and runs[0]["status"] == "success"
    assert http.get(f"{API}/flows").json()[0]["last_run"]["run_id"] == "r1"

    step = http.get(f"{API}/flow-runs/r1/steps/a").json()
    assert step["status"] == "success" and step["config"] == {"message": "hi there"}
    types = [e["type"] for e in step["events"]]
    assert types[0] == "step.started" and types[-1] == "step.finished"
    assert http.get(f"{API}/flow-runs/r1/steps/nope").status_code == 404

    lines = http.get(f"{API}/flow-runs/r1/events", params={"after": 1}).text.splitlines()
    assert json.loads(lines[0])["seq"] == 2 and json.loads(lines[-1])["type"] == "run.finished"
    sse = http.get(f"{API}/flow-runs/r1/events", headers={"Accept": "text/event-stream", "Last-Event-ID": "2"}).text
    assert sse.startswith("id: 3\nevent: ") and "\ndata: {" in sse and "event: run.finished" in sse

    assert http.post(f"{API}/flows/hello/runs", json={"run_id": "r1"}).status_code == 400
    assert http.delete(f"{API}/flow-runs/r1").status_code == 204
    assert http.get(f"{API}/flow-runs/r1").status_code == 404


def test_streamed_run_with_interaction(env):
    http, store = env["http"], env["store"]
    http.put(
        f"{API}/flows/ask",
        json={
            "definition": {
                "steps": [
                    {"id": "ok", "processor": "interaction", "config": {"prompt": "Go?"}},
                    {"id": "b", "processor": "echo", "depends_on": "ok", "config": {"message": "done"}},
                ]
            }
        },
    )
    with http.stream(
        "POST", f"{API}/flows/ask/runs", json={"run_id": "w1"}, headers={"Accept": "application/x-ndjson"}
    ) as r:
        events = [json.loads(line) for line in r.iter_lines() if line]
    assert events[-1]["type"] == "run.waiting"
    assert http.get(f"{API}/flow-runs", params={"status": "waiting"}).json()[0]["pending_interactions"] == ["ok:answer"]

    assert http.post(f"{API}/flow-runs/w1/interactions/ok:answer", json={"answer": "maybe"}).status_code == 400
    with http.stream(
        "POST",
        f"{API}/flow-runs/w1/interactions/ok:answer",
        json={"answer": True},
        headers={"Accept": "application/x-ndjson"},
    ) as r:
        resumed = [json.loads(line) for line in r.iter_lines() if line]
    assert resumed[0]["type"] == "interaction.answered" and resumed[-1]["type"] == "run.finished"
    assert store.get("w1").status == "success"


def test_cancel_and_resume(env):
    http, store = env["http"], env["store"]
    http.put(
        f"{API}/flows/slow",
        json={"definition": {"steps": [{"id": "a", "processor": "execute_command", "config": {"command": "sleep 5"}}]}},
    )
    http.post(f"{API}/flows/slow/runs", json={"run_id": "s1"})
    assert http.delete(f"{API}/flow-runs/s1").status_code == 409
    assert http.post(f"{API}/flow-runs/s1/cancel").json()["result"] == "cancelling"
    assert _wait_for(lambda: store.get("s1").status == "cancelled")

    # the flow changed: resuming needs force
    http.put(
        f"{API}/flows/slow",
        json={"definition": {"steps": [{"id": "a", "processor": "echo", "config": {"message": "fast"}}]}},
    )
    assert http.post(f"{API}/flow-runs/s1/resume", json={}).status_code == 409
    assert http.post(f"{API}/flow-runs/s1/resume", json={"force": True}).status_code == 200
    assert _wait_for(lambda: store.get("s1").status == "success")
    assert store.get("s1").output == {"message": "fast"}


def test_cancel_without_daemon_and_daemon_not_running(env):
    http, store = env["http"], env["store"]
    http.put(
        f"{API}/flows/ask",
        json={"definition": {"steps": [{"id": "ok", "processor": "interaction", "config": {"prompt": "?"}}]}},
    )
    http.post(f"{API}/flows/ask/runs", json={"run_id": "c1"})
    assert _wait_for(lambda: store.get("c1").status == "waiting")
    env["daemon"].available = False
    assert http.post(f"{API}/flows/ask/runs", json={}).status_code == 409
    assert http.post(f"{API}/flow-runs/c1/cancel").json() == {"run_id": "c1", "result": "cancelled"}
    assert store.get("c1").status == "cancelled"


def test_webhook_trigger(env, monkeypatch):
    http, store = env["http"], env["store"]
    monkeypatch.setenv("HOOK_TOKEN", "s3cret-token")
    http.put(
        f"{API}/flows/hook",
        json={
            "definition": {
                "secrets": {"HOOK_TOKEN": {}},
                "triggers": [{"webhook": True, "secret": "HOOK_TOKEN"}],
                "steps": [{"id": "a", "processor": "echo"}],
            }
        },
    )
    assert http.post(f"{API}/flows/hook/trigger", json={"x": 1}).status_code == 403
    assert http.post(f"{API}/flows/hook/trigger", params={"token": "wrong"}, json={"x": 1}).status_code == 403
    r = http.post(f"{API}/flows/hook/trigger", headers={"X-Geenii-Token": "s3cret-token"}, json={"x": 1})
    assert r.status_code == 201
    run_id = r.json()["run_id"]
    assert _wait_for(lambda: store.get(run_id).status == "success")
    snap = store.get(run_id)
    assert snap.input == {"x": 1} and snap.trigger == {"type": "webhook", "id": "webhook0"}
    http.put(f"{API}/flows/hello", json={"text": HELLO})
    assert http.post(f"{API}/flows/hello/trigger").status_code == 404


def test_flow_runner_status(env):
    status = env["http"].get(f"{API}/flow-runner").json()
    assert status["max_concurrent"] >= 1 and status["active"] == []
    assert env["http"].post(f"{API}/flow-runner/reload-triggers").json() == []

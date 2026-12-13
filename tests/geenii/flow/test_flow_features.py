"""Tests for the flow plan phases 0-3: strict definitions, env/secrets/services, events and run store, interactions."""

import json
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pydantic
import pytest

from geenii.flow import (
    Flow,
    FlowDefinitionError,
    FlowError,
    FlowEvent,
    FlowPolicy,
    FlowPolicyHitlController,
    FlowProcessor,
    FlowService,
    Interaction,
    InvalidAnswer,
    StepEvent,
    ToolRules,
    register_processor,
    register_service,
    service_method,
)
from geenii.flow.interaction import validate_answer
from geenii.flow.policy import decide
from geenii.flow.processor.http_request import HttpRequestProcessor
from geenii.flow.runner import FlowRunner
from geenii.flow.secrets import MASK
from geenii.flow.service.github import GithubService
from geenii.flow.store import RunStore, parse_duration
from geenii.flows import FlowRegistry


def _events(flow: Flow, **kwargs):
    events: list[FlowEvent] = []
    result = flow.run(on_event=events.append, **kwargs)
    return result, events


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# --- Phase 0: definition, output, failures, cancellation, fixes ---


def test_unknown_keys_are_errors():
    with pytest.raises(FlowDefinitionError) as e:
        Flow.from_dict({"name": "f", "steps": [], "servics": {}})
    assert e.value.diagnostics[0].path == "servics"
    with pytest.raises(FlowDefinitionError) as e:
        Flow.from_dict({"name": "f", "steps": [{"id": "a", "processor": "echo", "confg": {}}]})
    assert e.value.diagnostics[0].path == "steps.0.confg"
    # a list of services (the old example format) is rejected
    with pytest.raises(FlowDefinitionError, match="services"):
        Flow.from_dict({"name": "f", "services": [{"id": "x"}]})


def test_name_defaults_to_file_stem(tmp_path):
    with pytest.raises(FlowDefinitionError, match="no name"):
        Flow.from_dict({"steps": []})
    path = tmp_path / "my_flow.yaml"
    path.write_text("steps:\n  - id: a\n    processor: echo\n")
    assert Flow.from_file(path).name == "my_flow"


def test_full_definition_round_trip_and_layout():
    data = {
        "name": "f",
        "description": "d",
        "version": 2,
        "inputs": {"type": "object"},
        "env": {"A": "1", "B": None, "C": True},
        "secrets": {"TOKEN": None, "OTHER": {"name": "OTHER_ENV"}},
        "services": {"gh": {"type": "github", "config": {"owner": "x"}}, "shared": None},
        "policy": {"tools": {"allow": ["read_*"]}},
        "fail_fast": True,
        "output": "${a.message}",
        "edges": [["a", "b"]],
        "steps": [
            {"id": "a", "processor": "echo", "name": "Step A", "timeout": 3, "pause_before": True},
            {"id": "b", "processor": "echo"},
        ],
        "layout": {"a": {"x": 1, "y": 2}},
    }
    flow = Flow.from_dict(data)
    assert flow.version == "2"
    assert flow.env == {"A": "1", "B": None, "C": "true"}
    d = flow.to_dict()
    assert d["secrets"] == {"TOKEN": {}, "OTHER": {"name": "OTHER_ENV"}}
    assert d["services"] == {"gh": {"type": "github", "config": {"owner": "x"}}, "shared": {}}
    assert d["layout"] == {"a": {"x": 1, "y": 2}}
    assert Flow.from_dict(d).to_dict() == d
    # the layout doesn't change the version hash
    moved = Flow.from_dict({**data, "layout": {"a": {"x": 9}}})
    assert moved.version_hash() == flow.version_hash()
    assert Flow.from_dict({**data, "description": "x"}).version_hash() != flow.version_hash()


def test_explicit_output_and_leaf_outputs():
    steps = [
        {"id": "a", "processor": "echo", "config": {"message": "A"}},
        {"id": "b", "processor": "echo", "config": {"message": "B"}},
    ]
    assert Flow("f", steps).run().output == {"a": {"message": "A"}, "b": {"message": "B"}}
    assert Flow("f", steps, output="${a.message}-${b.message}").run().output == "A-B"
    assert Flow("f", steps, output={"x": "${b}"}).run().output == {"x": {"message": "B"}}
    # a failed run doesn't resolve the explicit output
    failing = [*steps, {"id": "c", "processor": "execute_command", "config": {"command": "false", "check": True}}]
    assert Flow("f", failing, output="${a.message}").run().output is None


def test_inputs_schema_is_checked():
    flow = Flow("f", [{"id": "a", "processor": "echo"}], inputs={"type": "object", "required": ["n"]})
    result = flow.run(input_data={})
    assert result.status == "failed"
    assert "Invalid input" in result.error
    assert result.get("a").status == "skipped"
    assert flow.run(input_data={"n": 1}).status == "success"


def test_cancel_kills_a_running_command():
    flow = Flow("f", [{"id": "a", "processor": "execute_command", "config": {"command": "sleep 10"}}])
    ctxs = []
    timer = threading.Timer(0.3, lambda: ctxs[0].cancel("test"))
    started = time.monotonic()
    timer.start()
    result, events = _events(flow, on_start=ctxs.append)
    assert time.monotonic() - started < 5
    assert result.status == "cancelled"
    assert result.get("a").status == "cancelled"
    assert events[-1].data["cancel_reason"] == "test"


def test_step_timeout():
    flow = Flow(
        "f",
        [
            {"id": "a", "processor": "execute_command", "config": {"command": "sleep 10"}, "timeout": 0.3},
            {"id": "b", "processor": "echo", "depends_on": "a"},
        ],
    )
    started = time.monotonic()
    result = flow.run()
    assert time.monotonic() - started < 5
    assert result.status == "failed"
    assert result.get("a").error.startswith("TimeoutError")
    assert result.get("b").status == "skipped"


@register_processor("test_ticker")
class TickerProcessor(FlowProcessor):
    def process(self, input_data, ctx):
        for i in range(100):
            time.sleep(0.05)
            yield StepEvent("progress", i)
        return "done"


def test_step_timeout_stops_a_generator_between_events():
    result = Flow("f", [{"id": "a", "processor": "test_ticker", "timeout": 0.2}]).run()
    assert result.get("a").status == "failed"
    assert "TimeoutError" in result.get("a").error


def test_read_http_is_a_deprecated_alias(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(200, text="ok")

    monkeypatch.setattr(HttpRequestProcessor, "transport", httpx.MockTransport(handler))
    flow = Flow(
        "f",
        [{"id": "a", "processor": "read_http", "config": {"url": "http://t/", "method": "POST", "form": {"x": "1"}}}],
    )
    result, events = _events(flow)
    assert result.status == "success"
    assert seen["body"] == "x=1"
    assert any(e.type == "run.warning" and "deprecated" in e.data["message"] for e in events)
    assert any(d.severity == "warning" and "deprecated" in d.message for d in flow.validate())
    with pytest.raises(pydantic.ValidationError):
        HttpRequestProcessor({"url": "x", "form": {}, "content": "y"})


def test_execute_script_python_option():
    flow = Flow(
        "f",
        [{"id": "a", "processor": "execute_script", "config": {"script": "print('hi')", "python": sys.executable}}],
    )
    assert flow.run().output["stdout"] == "hi\n"


def test_registry_get_prefers_later_dirs(tmp_path):
    user, project = tmp_path / "user", tmp_path / "project"
    user.mkdir()
    project.mkdir()
    (user / "f.yaml").write_text("")
    (user / "g.yaml").write_text("")
    (project / "f.json").write_text("")
    reg = FlowRegistry()
    reg.load_all_from_dir(str(user))
    reg.load_all_from_dir(str(project))
    assert reg.get("f").filepath == str(project / "f.json")
    assert reg.get("g").source == str(user)
    assert reg.get("nope") is None
    assert [f.name for f in reg.unique()] == ["f", "g"]


def test_processor_metadata():
    from geenii.flow.flow import get_step_processor_class

    meta = get_step_processor_class("http_request").describe()
    assert meta["name"] == "http_request" and meta["aliases"] == ["read_http"]
    assert meta["category"] == "network"
    assert "url" in meta["config_schema"]["properties"]
    assert "status" in meta["output_schema"]["properties"]


def test_validate_diagnostics():
    flow = Flow(
        "f",
        [
            {"id": "a", "processor": "execute_command", "config": {}},  # missing command
            {"id": "b", "processor": "execute_command", "config": {"command": "x", "timeout": "${vars.t}"}},
            {"id": "c", "processor": "service_call", "config": {"service": "nope", "method": "m"}},
            {"id": "d", "processor": "echo", "config": {"message": "${env.UNDECLARED}"}, "pause_before": True},
            {"id": "e", "processor": "missing_processor"},
        ],
        services={"gh": {"type": "github", "config": {"timeout": "slow"}}, "bad": {"type": "nope"}},
        policy={"tools": {"ask": ["x"]}},
    )
    diags = {(d.severity, d.path): d for d in flow.validate(shared_services={})}
    assert ("error", "steps.0.config.command") in diags
    assert not any(p and p.startswith("steps.1.config") for _, p in diags)  # references aren't checked
    assert diags[("error", "steps.2.config")].message == "Step 'c': unknown service 'nope'"
    assert ("warning", "steps.3.config") in diags  # undeclared env
    assert ("warning", "steps.3.pause_before") in diags
    assert ("error", "steps.4.processor") in diags
    assert ("error", "services.gh.config.timeout") in diags
    assert ("error", "services.bad.type") in diags
    assert ("warning", "policy.tools.ask") in diags


# --- Phase 1: env, secrets, services ---


def test_env_resolution(monkeypatch):
    monkeypatch.setenv("FROM_PROCESS", "proc")
    flow = Flow(
        "f",
        [
            {
                "id": "a",
                "processor": "echo",
                "config": {"message": "${env.WITH_DEFAULT} ${env.FROM_PROCESS} [${env.UNSET}] [${env.NOT_DECLARED}]"},
            }
        ],
        env={"WITH_DEFAULT": "dflt", "FROM_PROCESS": "x", "UNSET": None},
    )
    result, events = _events(flow)
    assert result.output == {"message": "dflt proc [] []"}
    warnings = [e.data["message"] for e in events if e.type == "run.warning"]
    assert any("'UNSET' is not set" in w for w in warnings)
    assert any("'NOT_DECLARED' is not declared" in w for w in warnings)
    # the run's env overrides the process env and the defaults
    assert flow.run(env={"WITH_DEFAULT": "over"}).output["message"].startswith("over proc")


def test_flow_env_is_merged_into_command_env():
    flow = Flow(
        "f",
        [
            {
                "id": "a",
                "processor": "execute_command",
                "config": {"command": "sh -c 'echo $FLOW_VAR-$STEP_VAR'", "env": {"STEP_VAR": "s"}},
            }
        ],
        env={"FLOW_VAR": "f", "STEP_VAR": "overridden"},
    )
    assert flow.run().output["stdout"] == "f-s\n"


def test_secrets_are_masked(tmp_path):
    flow = Flow(
        "f",
        [
            {"id": "a", "processor": "echo", "config": {"message": "token=${secrets.TOKEN}"}},
            {"id": "b", "processor": "test_fail_with", "config": {"message": "${secrets.TOKEN}"}, "depends_on": "a"},
        ],
        secrets={"TOKEN": {}},
    )
    snapshots = []
    result, events = _events(flow, env={"TOKEN": "s3cret-value"}, snapshot=snapshots.append)
    # processors get the real value
    assert result.get("a").output == {"message": "token=s3cret-value"}
    dumped = json.dumps([e.model_dump(mode="json") for e in events])
    assert "s3cret-value" not in dumped and MASK in dumped
    final = snapshots[-1].to_json()
    assert "s3cret-value" not in final
    assert result.get("b").error == f"ValueError: bad {MASK}"


@register_processor("test_fail_with")
class FailWithProcessor(FlowProcessor):
    def process(self, input_data, ctx):
        raise ValueError(f"bad {self.config['message']}")


class _CounterConfig(pydantic.BaseModel):
    start: int = 0
    label: str = ""


@register_service("test_counter")
class CounterService(FlowService):
    """Counts calls"""

    config_model = _CounterConfig
    opened = 0
    closed = 0

    def open(self):
        type(self).opened += 1
        self.count = self.config.start

    def close(self):
        type(self).closed += 1

    def values(self) -> dict:
        return {"label": self.config.label, "start": self.config.start}

    @service_method
    def increment(self, by: int = 1) -> int:
        """Add to the counter"""
        self.count += by
        return self.count

    def not_callable(self):
        return "secret"


@register_processor("test_use_counter")
class UseCounterProcessor(FlowProcessor):
    def process(self, input_data, ctx):
        return ctx.service(self.config["service"], CounterService).increment(10)


def test_services_values_methods_and_lifecycle():
    CounterService.opened = CounterService.closed = 0
    flow = Flow(
        "f",
        [
            {
                "id": "a",
                "processor": "service_call",
                "config": {"service": "c", "method": "increment", "args": {"by": 2}},
            },
            {"id": "b", "processor": "test_use_counter", "config": {"service": "c"}, "depends_on": "a"},
            {"id": "c", "processor": "echo", "config": {"message": "${services.c.label}"}, "depends_on": "b"},
            {"id": "d", "processor": "service_call", "config": {"service": "c", "method": "not_callable"}},
        ],
        services={"c": {"type": "test_counter", "config": {"start": "${vars.start}", "label": "L"}}},
        variables={"start": 5},
    )
    result = flow.run()
    assert result.get("a").output == 7
    assert result.get("b").output == 17  # same instance within the run
    assert result.get("c").output == {"message": "L"}
    assert "no callable method 'not_callable'" in result.get("d").error
    assert (CounterService.opened, CounterService.closed) == (1, 1)
    meta = CounterService.describe_type()
    assert meta["methods"]["increment"] == {"description": "Add to the counter", "parameters": ["by"]}


def test_shared_service_definitions(isolated_geenii_home):
    services = isolated_geenii_home / ".geenii" / "services"
    services.mkdir(parents=True)
    (services / "counter.yaml").write_text(
        "type: test_counter\nconfig:\n  label: ${env.LABEL}\n  start: 1\nenv:\n  LABEL: from-shared\n"
    )
    flow = Flow(
        "f",
        [
            {"id": "a", "processor": "echo", "config": {"message": "${services.counter.label}"}},
            {"id": "b", "processor": "service_call", "config": {"service": "counter", "method": "increment"}},
        ],
    )
    result = flow.run()
    assert result.get("a").output == {"message": "from-shared"}
    assert result.get("b").output == 2
    assert not [d for d in flow.validate() if d.severity == "error"]
    # a flow may override config keys of a shared service
    override = Flow("f", flow.steps, services={"counter": {"config": {"start": 100}}})
    assert override.run().get("b").output == 101


def test_github_service(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("authorization"), request.content))
        return httpx.Response(201, json={"number": 7})

    monkeypatch.setattr(GithubService, "transport", httpx.MockTransport(handler))
    flow = Flow(
        "f",
        [
            {
                "id": "issue",
                "processor": "service_call",
                "config": {"service": "gh", "method": "create_issue", "args": {"title": "T", "repo": "r"}},
            }
        ],
        secrets={"GH_TOKEN": {}},
        services={"gh": {"type": "github", "config": {"owner": "o", "token": "${secrets.GH_TOKEN}"}}},
    )
    result = flow.run(env={"GH_TOKEN": "tok123"})
    assert result.status == "success", result.get("issue").error
    assert result.output == {"number": 7}
    method, path, auth, body = calls[0]
    assert (method, path, auth) == ("POST", "/repos/o/r/issues", "Bearer tok123")
    assert json.loads(body)["title"] == "T"


# --- Phase 2: events and run store ---


def _store(tmp_path) -> RunStore:
    return RunStore(tmp_path / "runs")


def test_runner_persists_runs_and_events(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    flow = Flow("f", [{"id": "a", "processor": "echo", "config": {"message": "${input}"}}])
    run_id = runner.start(flow, "hello", run_id="r1")
    snap = store.get(run_id)
    assert snap.status == "success" and snap.owner == "user@localhost" and snap.flow_name == "f"
    assert snap.output == {"message": "hello"} and snap.finished_at is not None
    events = store.read_events(run_id)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    assert events[0].type == "run.started" and events[-1].type == "run.finished"
    assert [e.type for e in store.read_events(run_id, after_seq=len(events) - 1)] == ["run.finished"]
    assert list(store.follow_events(run_id))[-1].type == "run.finished"
    with pytest.raises(FlowError, match="already exists"):
        runner.start(flow, run_id="r1")
    with pytest.raises(FlowError, match="Invalid run id"):
        store.get("../x")


def test_store_list_and_purge(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    runner.start(Flow("ok", [{"id": "a", "processor": "echo"}]), run_id="ok1")
    runner.start(Flow("wait", [{"id": "a", "processor": "interaction", "config": {"prompt": "?"}}]), run_id="w1")
    assert {s.context_id for s in store.list()} == {"ok1", "w1"}
    assert [s.context_id for s in store.list(status="waiting")] == ["w1"]
    assert [s.context_id for s in store.list(flow="ok")] == ["ok1"]
    # age the runs
    for run_id in ("ok1", "w1"):
        snap = store.get(run_id)
        old = datetime.now(UTC) - timedelta(days=10)
        store.save_snapshot(
            snap.model_copy(update={"finished_at": old if snap.finished_at else None, "updated_at": old})
        )
    assert store.purge_expired(days=7) == ["ok1"]  # waiting runs are never purged
    assert store.purge_expired(days=0) == []
    assert parse_duration("3d") == timedelta(days=3) and parse_duration("12h") == timedelta(hours=12)
    with pytest.raises(ValueError):
        parse_duration("soon")


@register_processor("test_flaky")
class FlakyProcessor(FlowProcessor):
    """Fails while the file in config.flag exists"""

    def process(self, input_data, ctx):
        from pathlib import Path

        if Path(self.config["flag"]).exists():
            raise RuntimeError("flag is set")
        return "ok"


def test_resume_failed_run(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    flag = tmp_path / "flag"
    flag.touch()
    flow = Flow(
        "f",
        [
            {"id": "a", "processor": "echo", "config": {"message": "A"}},
            {"id": "b", "processor": "test_flaky", "config": {"flag": str(flag)}, "depends_on": "a"},
            {"id": "c", "processor": "echo", "depends_on": "b"},
        ],
    )
    run_id = runner.start(flow)
    snap = store.get(run_id)
    assert snap.status == "failed" and snap.get("c").status == "skipped"
    seq = store.last_seq(run_id)

    flag.unlink()
    runner.resume(run_id)
    snap = store.get(run_id)
    assert snap.status == "success"
    assert snap.attempts == {"a": 1, "b": 2, "c": 1}  # 'a' was kept, 'b' re-ran
    assert snap.get("c").output == {"message": "ok"}
    resumed = store.read_events(run_id, after_seq=seq)
    assert resumed[0].type == "run.resumed" and resumed[0].seq == seq + 1
    assert resumed[0].data["kept"] == ["a"]
    with pytest.raises(FlowError, match="already succeeded"):
        runner.resume(run_id)


def test_resume_refuses_a_changed_flow(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    flow = Flow("f", [{"id": "a", "processor": "test_fail"}])
    run_id = runner.start(flow)
    changed = Flow("f", [{"id": "a", "processor": "echo"}])
    with pytest.raises(FlowError, match="changed"):
        runner.resume(run_id, flow=changed)
    runner.resume(run_id, flow=changed, force=True)
    assert store.get(run_id).status == "success"


def test_background_run_and_cancel(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    flow = Flow("f", [{"id": "a", "processor": "execute_command", "config": {"command": "sleep 10"}}])
    run_id = runner.start(flow, background=True)
    assert _wait_for(lambda: any(e.type == "step.started" for e in store.read_events(run_id)))
    assert runner.is_active(run_id)
    assert runner.cancel(run_id) == "cancelling"
    result = runner.wait(run_id, timeout=5)
    assert result.status == "cancelled"
    assert store.get(run_id).status == "cancelled"
    assert not runner.is_active(run_id)


def test_cancel_request_from_another_process(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    flow = Flow("f", [{"id": "a", "processor": "execute_command", "config": {"command": "sleep 10"}}])
    run_id = runner.start(flow, background=True)
    assert _wait_for(lambda: store.exists(run_id) and store.get(run_id).running == ["a"])
    store.request_cancel(run_id)  # what `geenii flow cancel` does for a run of another process
    assert runner.wait(run_id, timeout=5).status == "cancelled"
    assert not store.cancel_requested(run_id)


def test_mark_interrupted(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    run_id = runner.start(Flow("f", [{"id": "a", "processor": "echo"}]))
    snap = store.get(run_id)
    store.save_snapshot(snap.model_copy(update={"status": "running", "pid": 999_999_999}))
    assert runner.mark_interrupted() == [run_id]
    assert store.get(run_id).status == "failed" and store.get(run_id).error == "interrupted"


# --- Phase 3: interactions, breakpoints, tool policy ---


def _ask_flow(**config):
    return Flow(
        "f",
        [
            {"id": "a", "processor": "echo", "config": {"message": "A"}},
            {"id": "ask", "processor": "interaction", "config": {"prompt": "Go?", **config}, "depends_on": "a"},
            {"id": "after", "processor": "echo", "config": {"message": "${ask}"}, "depends_on": "ask"},
        ],
    )


def test_interaction_suspends_and_answer_resumes(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    run_id = runner.start(_ask_flow())
    snap = store.get(run_id)
    assert snap.status == "waiting"
    assert [i.id for i in snap.pending_interactions] == ["ask:answer"]
    assert snap.get("ask").status == "waiting" and snap.pending == ["after"]
    events = store.read_events(run_id)
    assert events[-1].type == "run.waiting"
    assert events[-1].data["interactions"][0]["prompt"] == "Go?"

    with pytest.raises(InvalidAnswer):
        runner.answer(run_id, "ask:answer", "maybe")
    with pytest.raises(FlowError, match="no interaction"):
        runner.answer(run_id, "nope", True)
    assert runner.answer(run_id, "ask:answer", "yes") == "resumed"
    snap = store.get(run_id)
    assert snap.status == "success"
    assert snap.get("after").output == {"message": True}
    assert snap.attempts == {"a": 1, "ask": 2, "after": 1}
    types = [e.type for e in store.read_events(run_id)]
    assert types.index("interaction.answered") < types.index("run.resumed") < types.index("run.finished")


def test_live_responder_answers_right_away():
    asked = []

    def responder(interaction: Interaction):
        asked.append(interaction)
        return "b"

    flow = _ask_flow(kind="choice", choices=["a", "b"])
    result = flow.run(responder=responder)
    assert result.status == "success"
    assert result.get("after").output == {"message": "b"}
    assert asked[0].id == "ask:answer" and asked[0].step_id == "ask"


def test_rejected_approval():
    assert _ask_flow().run(responder=lambda i: False).get("ask").status == "failed"
    result = _ask_flow(on_reject="false").run(responder=lambda i: "no")
    assert result.get("after").output == {"message": False}


def test_validate_answers():
    form = Interaction(id="x", kind="form", prompt="p", schema={"type": "object", "required": ["n"]})
    assert validate_answer(form, {"n": 1}) == {"n": 1}
    with pytest.raises(InvalidAnswer):
        validate_answer(form, {})
    with pytest.raises(InvalidAnswer):
        validate_answer(Interaction(id="x", kind="choice", prompt="p", choices=["a"]), "b")
    assert validate_answer(Interaction(id="x", prompt="p"), "Y") is True


def test_breakpoints(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    flow = Flow(
        "f",
        [
            {"id": "a", "processor": "echo"},
            {"id": "b", "processor": "echo", "depends_on": "a"},
            {"id": "c", "processor": "echo", "depends_on": "b"},
        ],
    )
    run_id = runner.start(flow, breakpoints=["b"])
    snap = store.get(run_id)
    assert snap.status == "waiting" and snap.pending_interactions[0].id == "b:pause"
    runner.answer(run_id, "b:pause", True)
    assert store.get(run_id).status == "success"

    run_id = runner.start(flow, breakpoints=["b"])
    runner.answer(run_id, "b:pause", False)
    snap = store.get(run_id)
    assert snap.get("b").cause == "rejected at breakpoint"
    assert snap.get("c").status == "skipped"

    paused = Flow("f", [{"id": "a", "processor": "echo", "pause_before": True}])
    assert paused.run().status == "waiting"
    with pytest.raises(FlowError, match="unknown step"):
        flow.run(breakpoints=["nope"])


def test_secret_answers_are_not_stored(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store)
    flow = Flow(
        "f",
        [
            {
                "id": "pw",
                "processor": "interaction",
                "config": {"kind": "input", "prompt": "Password?", "secret": True},
            },
            {"id": "use", "processor": "echo", "config": {"message": "pw=${pw}"}, "depends_on": "pw"},
        ],
    )
    run_id = runner.start(flow)
    runner.answer(run_id, "pw:answer", "hunter22")
    snap = store.get(run_id)
    assert snap.status == "success"
    assert snap.answers == {"pw:answer": MASK}
    assert "hunter22" not in (tmp_path / "runs").joinpath("user@localhost", run_id, "run.json").read_text()
    assert "hunter22" not in (tmp_path / "runs").joinpath("user@localhost", run_id, "events.ndjson").read_text()


def test_tool_rules():
    rules = ToolRules(allow=["read_*", "mcp:fs/*"], ask=["mcp:github/create_*"], deny=["read_secret"])
    assert rules.decide("read_file") == "allow"
    assert rules.decide("read_secret") == "deny"
    assert rules.decide("mcp:github/create_issue") == "ask"
    assert rules.decide("write_file") == "deny"
    flow_policy = FlowPolicy(tools=rules)
    step_policy = FlowPolicy(tools=ToolRules(allow=["read_file", "mcp:github/create_issue"]))
    assert decide("read_file", flow_policy, step_policy) == "allow"
    assert decide("mcp:fs/list", flow_policy, step_policy) == "deny"  # narrowed by the step
    assert decide("mcp:github/create_issue", flow_policy, step_policy) == "ask"  # never widened
    assert decide("anything", None) == "deny"


@register_processor("test_tool_calls")
class ToolCallsProcessor(FlowProcessor):
    def process(self, input_data, ctx):
        hitl = FlowPolicyHitlController(ctx, ctx.policy, timeout=5)
        return {
            tool: hitl.request_tool_execution(tool, {"x": 1}, f"call{i}") for i, tool in enumerate(self.config["tools"])
        }


def _tool_flow():
    return Flow(
        "f",
        [{"id": "agent", "processor": "test_tool_calls", "config": {"tools": ["read_file", "rm", "deploy"]}}],
        policy={"tools": {"allow": ["read_file"], "ask": ["deploy"]}},
    )


def test_tool_policy_with_responder_and_without():
    result, events = _events(_tool_flow(), responder=lambda i: True)
    assert result.output == {"read_file": True, "rm": False, "deploy": True}
    calls = [e.data for e in events if e.type == "step.tool_call"]
    assert [(c["tool"], c["decision"]) for c in calls] == [("read_file", "allow"), ("rm", "deny"), ("deploy", "ask")]
    # nobody can answer: the call is denied, the step doesn't suspend
    result, events = _events(_tool_flow())
    assert result.status == "success"
    assert result.output["deploy"] is False
    assert any("Nobody can approve" in e.data["message"] for e in events if e.type == "run.warning")


def test_tool_approval_delivered_live(tmp_path):
    store = _store(tmp_path)
    runner = FlowRunner(store, live_answers=True)
    run_id = runner.start(_tool_flow(), background=True)
    assert _wait_for(lambda: any(e.type == "interaction.requested" for e in store.read_events(run_id)))
    iid = next(e for e in store.read_events(run_id) if e.type == "interaction.requested").data["id"]
    assert iid == "agent:tool:call2"
    assert runner.answer(run_id, iid, True) == "delivered"
    result = runner.wait(run_id, timeout=5)
    assert result.output == {"read_file": True, "rm": False, "deploy": True}

"""Tests for the flow plan phases 4-6: AI/tool/MCP processors, sub-flows, conditions, retries, loops, triggers, daemon runner."""

import json
import os
import time
from datetime import datetime, timedelta

import pydantic
import pytest

from geenii.flow import Flow, FlowEvent, FlowProcessor, StepEvent, register_processor
from geenii.flow.daemon import FlowRunnerService
from geenii.flow.expr import ExpressionError, check, evaluate
from geenii.flow.runner import FlowRunner
from geenii.flow.service.mcp import McpService
from geenii.flow.store import RunStore
from geenii.flow.triggers import TriggerSpec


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


# --- conditions ---


def test_expressions():
    values = {"a.rc": 0, "b": {"n": 5}, "b.n": 5, "s": "prod", "t": True, "items": [1, 2]}

    def lookup(ref):
        return values[ref]

    assert evaluate("${a.rc} == 0", lookup) is True
    assert evaluate("${b.n} > 3 and ${s} in ['staging', 'prod']", lookup) is True
    assert evaluate('not ${t} or ${s} == "dev"', lookup) is False
    assert evaluate("0 < ${b.n} <= 5", lookup) is True
    assert evaluate("${b.n} != 5", lookup) is False
    assert evaluate("2 not in ${items}", lookup) is False
    assert evaluate("-1 < ${a.rc}", lookup) is True
    assert evaluate("true and null", lookup) is None
    assert evaluate(False, lookup) is False
    with pytest.raises(ExpressionError):
        evaluate("${s} < 3", lookup)  # different types
    for bad in ("__import__('os')", "${b}.n", "x == 1", "${a.rc} +", "${items}[0]", "lambda: 1"):
        with pytest.raises(ExpressionError):
            check(bad)
            evaluate(bad, lookup)


def test_when_skips_and_dependents_still_run():
    flow = Flow.from_dict(
        {
            "name": "w",
            "vars": {"n": 2},
            "steps": [
                {"id": "a", "processor": "echo", "config": {"message": "x"}},
                {"id": "b", "processor": "echo", "depends_on": "a", "when": "${vars.n} > 5"},
                {"id": "c", "processor": "echo", "depends_on": "b", "config": {"message": "after"}},
                {"id": "d", "processor": "echo", "depends_on": "a", "when": "${a.message} == 'x'"},
            ],
        }
    )
    result, events = _events(flow)
    assert result.status == "success"
    assert result.get("b").status == "skipped" and result.get("b").cause == "when: false"
    assert result.get("c").status == "success"
    assert result.get("d").status == "success"
    assert any(e.type == "step.skipped" and e.step_id == "b" and e.data["cause"] == "when: false" for e in events)


def test_when_with_only_skipped_steps_left_continues():
    # the skipped step is the only ready step: the scheduler must go on with its dependents
    flow = Flow.from_dict(
        {
            "name": "w",
            "steps": [
                {"id": "a", "processor": "echo", "when": False},
                {"id": "b", "processor": "echo", "depends_on": "a", "config": {"message": "b"}},
            ],
        }
    )
    result = flow.run()
    assert [s.status for s in result.steps] == ["skipped", "success"]


def test_when_errors():
    flow = Flow.from_dict(
        {
            "name": "w",
            "steps": [
                {"id": "a", "processor": "echo", "when": "${nope.x} == 1"},
                {"id": "b", "processor": "echo", "depends_on": "a"},
            ],
        }
    )
    result = flow.run()
    assert result.status == "failed"
    assert result.get("a").status == "failed" and "when:" in result.get("a").error
    assert result.get("b").status == "skipped"
    bad = Flow.from_dict({"name": "w", "steps": [{"id": "a", "processor": "echo", "when": "open('x')"}]})
    assert any(d.path == "steps.0.when" and d.severity == "error" for d in bad.validate(shared_services={}))


# --- retries ---

_ATTEMPTS: dict[str, int] = {}


class _FlakyConfig(pydantic.BaseModel):
    key: str
    fail_times: int


@register_processor("test_fails_n_times")
class FailsNTimes(FlowProcessor):
    config_model = _FlakyConfig

    def process(self, input_data, ctx):
        _ATTEMPTS[self.config.key] = _ATTEMPTS.get(self.config.key, 0) + 1
        if _ATTEMPTS[self.config.key] <= self.config.fail_times:
            raise ValueError(f"attempt {_ATTEMPTS[self.config.key]} failed")
        return {"attempts": _ATTEMPTS[self.config.key], "attempt": ctx.attempt}


def test_retry_until_success(tmp_path):
    flow = Flow.from_dict(
        {
            "name": "r",
            "steps": [
                {
                    "id": "a",
                    "processor": "test_fails_n_times",
                    "config": {"key": "r1", "fail_times": 2},
                    "retry": {"attempts": 3, "delay": 0},
                }
            ],
        }
    )
    store = RunStore(tmp_path / "runs")
    FlowRunner(store).start(flow, run_id="r1")
    snap = store.get("r1")
    assert snap.status == "success"
    assert snap.get("a").output == {"attempts": 3, "attempt": 3}
    assert snap.get("a").attempt == 3 and snap.attempts["a"] == 3
    retries = [e for e in store.read_events("r1") if e.type == "step.retry"]
    assert [e.data["attempt"] for e in retries] == [2, 3]
    assert "attempt 1 failed" in retries[0].data["error"]


def test_retry_gives_up_and_backoff():
    flow = Flow.from_dict(
        {
            "name": "r",
            "steps": [
                {"id": "a", "processor": "test_fails_n_times", "config": {"key": "r2", "fail_times": 5}, "retry": 2}
            ],
        }
    )
    flow.steps[0].retry.delay = 0
    result = flow.run()
    assert result.status == "failed" and result.get("a").attempt == 2
    from geenii.flow.flow import RetrySpec

    spec = RetrySpec(attempts=5, delay=1, backoff=2, max_delay=3)
    assert [spec.delay_before(n) for n in (2, 3, 4, 5)] == [1, 2, 3, 3]


# --- loops ---


def test_foreach_over_list_dict_and_reference():
    flow = Flow.from_dict(
        {
            "name": "l",
            "vars": {"items": ["x", "y"], "map": {"k": 1}},
            "steps": [
                {
                    "id": "a",
                    "processor": "echo",
                    "foreach": "${vars.items}",
                    "config": {"message": "${foreach.index}:${foreach.item}"},
                },
                {"id": "b", "processor": "transform", "foreach": "${vars.map}", "config": {"value": "${foreach.item}"}},
                {"id": "c", "processor": "echo", "foreach": [], "config": {"message": "never"}},
            ],
        }
    )
    result, events = _events(flow)
    assert result.get("a").output == [{"message": "0:x"}, {"message": "1:y"}]
    assert result.get("b").output == [{"key": "k", "value": 1}]
    assert result.get("c").output == []
    assert [e.data for e in events if e.type == "step.progress" and e.step_id == "a"] == [
        {"index": 0, "count": 2},
        {"index": 1, "count": 2},
    ]
    assert Flow.from_dict(
        {"name": "l", "steps": [{"id": "a", "processor": "echo", "config": {"message": "${foreach.item}"}}]}
    ).check_references()


def test_foreach_errors_and_interactions(tmp_path):
    bad = Flow.from_dict(
        {"name": "l", "steps": [{"id": "a", "processor": "echo", "foreach": "${vars.x}"}], "vars": {"x": 3}}
    )
    result = bad.run()
    assert result.status == "failed" and "foreach needs a list" in result.get("a").error

    asks = Flow.from_dict(
        {
            "name": "l",
            "steps": [
                {
                    "id": "ok",
                    "processor": "interaction",
                    "foreach": [1, 2],
                    "config": {"prompt": "Item ${foreach.item}?"},
                }
            ],
        }
    )
    seen = []

    def responder(interaction):
        seen.append(interaction.id)
        return True

    assert asks.run(responder=responder).status == "success"
    assert seen == ["ok[0]:answer", "ok[1]:answer"]


# --- simple processors ---


def test_transform_and_write_file(tmp_path):
    target = tmp_path / "out" / "data.yaml"
    flow = Flow.from_dict(
        {
            "name": "t",
            "steps": [
                {"id": "a", "processor": "echo", "config": {"message": "hi"}},
                {
                    "id": "b",
                    "processor": "transform",
                    "depends_on": "a",
                    "config": {"value": {"greeting": "${a.message}", "n": [1, 2]}},
                },
                {"id": "c", "processor": "write_file", "depends_on": "b", "config": {"path": str(target)}},
                {
                    "id": "d",
                    "processor": "write_file",
                    "depends_on": "c",
                    "config": {"path": str(tmp_path / "log.txt"), "content": "line\n", "mode": "append"},
                },
                {
                    "id": "e",
                    "processor": "write_file",
                    "depends_on": "d",
                    "config": {"path": str(tmp_path / "log.txt"), "content": "x", "mode": "create"},
                },
            ],
        }
    )
    result = flow.run()
    assert result.get("b").output == {"greeting": "hi", "n": [1, 2]}
    assert "greeting: hi" in target.read_text()
    assert (tmp_path / "log.txt").read_text() == "line\n"
    assert result.get("e").status == "failed" and "FileExistsError" in result.get("e").error


# --- llm ---


@pytest.fixture
def fake_llm(monkeypatch):
    from geenii import ai
    from geenii.provider.fake.provider import FakeProvider

    provider = FakeProvider()
    monkeypatch.setattr(ai, "get_ai_completion_provider", lambda model: (provider, "fake", "test"))
    return provider


def test_llm_processor(fake_llm):
    from geenii.chat_models import JsonContent

    fake_llm.enqueue("Hello Phil")
    fake_llm.enqueue_parts([JsonContent(data={"ok": True})])
    fake_llm.enqueue('```json\n{"ok": "yes"}\n```')
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    flow = Flow.from_dict(
        {
            "name": "l",
            "vars": {"who": "Phil"},
            "steps": [
                {
                    "id": "a",
                    "processor": "llm",
                    "config": {"model": "fake:test", "system": "be brief", "prompt": "Greet ${vars.who}"},
                },
                {
                    "id": "b",
                    "processor": "llm",
                    "depends_on": "a",
                    "config": {"model": "fake:test", "json_schema": schema},
                },
                {
                    "id": "c",
                    "processor": "llm",
                    "depends_on": "b",
                    "config": {"model": "fake:test", "json_schema": schema},
                },
            ],
        }
    )
    result, events = _events(flow)
    assert result.get("a").output["text"] == "Hello Phil"
    assert result.get("a").output["usage"]["input_tokens"] >= 0
    assert fake_llm.requests[0].prompt == "Greet Phil" and fake_llm.requests[0].system == ["be brief"]
    # the input of b is a's output (a dict), sent as JSON text
    assert '"text": "Hello Phil"' in fake_llm.requests[1].prompt
    assert fake_llm.requests[1].output_schema == schema
    assert result.get("b").output["data"] == {"ok": True}
    assert result.get("c").status == "failed" and "doesn't match json_schema" in result.get("c").error
    assert [e.step_id for e in events if e.type == "step.llm"] == ["a", "b", "c"]


# --- tools and policy ---


class _FakeTool:
    name = "fake_tool"

    def __init__(self):
        self.calls = []

    def invoke(self, args, env=None, *, ctx):
        from geenii.tool.common import ToolCallResult

        self.calls.append(args)
        if args.get("fail"):
            return ToolCallResult(text="broken", is_error=True)
        return ToolCallResult(text=f"got {args['x']}", structured_content={"x": args["x"]})


@pytest.fixture
def fake_tool(monkeypatch):
    from geenii.flow.processor import tool as tool_mod

    tool = _FakeTool()
    monkeypatch.setattr(tool_mod, "find_tool", lambda name: tool)
    monkeypatch.setattr("geenii.tools._log_tool_call", lambda *a, **k: None)
    return tool


def test_tool_processor(fake_tool):
    flow = Flow.from_dict(
        {
            "name": "t",
            "steps": [{"id": "a", "processor": "tool", "config": {"tool": "fake_tool", "arguments": {"x": 1}}}],
        }
    )
    result, events = _events(flow)
    assert result.get("a").output == {"text": "got 1", "data": {"x": 1}, "is_error": False}
    assert [e.data["decision"] for e in events if e.type == "step.tool_call"] == ["allow"]

    failing = Flow.from_dict(
        {
            "name": "t",
            "steps": [{"id": "a", "processor": "tool", "config": {"tool": "fake_tool", "arguments": {"fail": True}}}],
        }
    )
    assert "broken" in failing.run().get("a").error


def test_tool_policy_and_approval(fake_tool, tmp_path):
    denied = Flow.from_dict(
        {
            "name": "t",
            "policy": {"tools": {"allow": ["other"]}},
            "steps": [{"id": "a", "processor": "tool", "config": {"tool": "fake_tool", "arguments": {"x": 1}}}],
        }
    )
    result = denied.run()
    assert result.get("a").status == "failed" and "denied" in result.get("a").error
    assert fake_tool.calls == []

    ask = Flow.from_dict(
        {
            "name": "t",
            "steps": [
                {
                    "id": "a",
                    "processor": "tool",
                    "config": {"tool": "fake_tool", "arguments": {"x": 2}, "approve": True},
                }
            ],
        }
    )
    store = RunStore(tmp_path / "runs")
    runner = FlowRunner(store)
    runner.start(ask, run_id="t1")
    assert store.get("t1").status == "waiting"
    assert store.get("t1").pending_interactions[0].id == "a:tool"
    assert store.get("t1").pending_interactions[0].tool == {"name": "fake_tool", "arguments": {"x": 2}}
    assert fake_tool.calls == []
    runner.answer("t1", "a:tool", True)
    assert store.get("t1").status == "success" and fake_tool.calls == [{"x": 2}]


def test_policy_matches_both_mcp_names():
    from geenii.flow.policy import ToolRules, tool_name_aliases

    assert tool_name_aliases("mcp__fs__read") == ["mcp__fs__read", "mcp:fs/read"]
    rules = ToolRules(allow=["mcp:fs/*"], deny=["mcp__fs__write"])
    assert rules.decide("mcp__fs__read") == "allow"
    assert rules.decide("mcp:fs/write") == "deny"


# --- MCP ---


class _FakeMcpClient:
    instances: list["_FakeMcpClient"] = []

    def __init__(self, name, inline):
        self.name = name
        self.closed = False
        self.calls = []
        _FakeMcpClient.instances.append(self)

    def call_tool(self, tool, args):
        from mcp.types import CallToolResult, TextContent

        self.calls.append((tool, args))
        return CallToolResult(content=[TextContent(type="text", text=f"{tool}:{args}")], isError=tool == "bad")

    def list_tools(self):
        return [{"name": "echo"}]

    def list_resources(self):
        return []

    def get_resource_content(self, uri):
        return b"\xff\x00" if uri.endswith(".bin") else b"hello"

    def close(self):
        self.closed = True


@pytest.fixture
def fake_mcp(monkeypatch):
    _FakeMcpClient.instances.clear()
    monkeypatch.setattr(McpService, "client_factory", _FakeMcpClient)
    return _FakeMcpClient


def test_mcp_tool_and_resource(fake_mcp):
    flow = Flow.from_dict(
        {
            "name": "m",
            "services": {"fs": {"type": "mcp", "config": {"server": "filesystem"}}},
            "policy": {"tools": {"allow": ["mcp:filesystem/*"], "deny": ["mcp:filesystem/bad"]}},
            "steps": [
                {
                    "id": "a",
                    "processor": "mcp_tool",
                    "config": {"service": "fs", "tool": "echo", "arguments": {"x": 1}},
                },
                {
                    "id": "b",
                    "processor": "mcp_resource",
                    "depends_on": "a",
                    "config": {"service": "fs", "uri": "file:///a.txt"},
                },
                {
                    "id": "c",
                    "processor": "mcp_resource",
                    "depends_on": "b",
                    "config": {"server": "other", "uri": "file:///a.bin"},
                },
                {"id": "d", "processor": "mcp_tool", "depends_on": "c", "config": {"service": "fs", "tool": "bad"}},
                {
                    "id": "e",
                    "processor": "service_call",
                    "depends_on": "c",
                    "config": {"service": "fs", "method": "list_tools"},
                },
            ],
        }
    )
    result, events = _events(flow)
    assert result.get("a").output == {"content": "echo:{'x': 1}", "structured": None, "is_error": False}
    assert result.get("b").output == {"uri": "file:///a.txt", "text": "hello", "base64": None}
    assert result.get("c").output["base64"] == "/wA="
    assert result.get("d").status == "failed" and "denied" in result.get("d").error
    assert result.get("e").output == [{"name": "echo"}]
    # one client per service, closed at the end of the run
    assert len(fake_mcp.instances) == 2 and all(c.closed for c in fake_mcp.instances)
    assert {e.data["tool"] for e in events if e.type == "step.tool_call"} == {
        "mcp:filesystem/echo",
        "mcp:filesystem/bad",
    }


def test_mcp_service_config_validation():
    flow = Flow.from_dict({"name": "m", "services": {"x": {"type": "mcp", "config": {}}}, "steps": []})
    assert any("either `server` or `inline`" in d.message for d in flow.validate(shared_services={}))


# --- agent ---


def test_agent_processor_with_policy(monkeypatch):
    from geenii.agent import tasks as tasks_mod
    from geenii.agent.registry import AgentSpec
    from geenii.flow.processor import agent as agent_mod
    from geenii.provider.fake.provider import FakeProvider

    provider = FakeProvider()
    provider.enqueue_tool_call("read", {"file_path": "/etc/hosts"})
    provider.enqueue("Done: I could not read it.")
    monkeypatch.setattr(
        tasks_mod, "generate_chat_completion", lambda request, **kw: provider.generate_chat_completion(request)
    )
    monkeypatch.setattr(
        agent_mod,
        "agent_spec",
        lambda name: AgentSpec(name=name, model="fake:test", system="test", tools=["read"], skills=[], scope="global"),
    )
    flow = Flow.from_dict(
        {
            "name": "a",
            "policy": {"tools": {"allow": ["web_fetch"]}},
            "steps": [
                {"id": "ag", "processor": "agent", "config": {"agent": "helper", "prompt": "read the hosts file"}}
            ],
        }
    )
    result, events = _events(flow)
    assert result.status == "success", result.get("ag").error
    out = result.get("ag").output
    assert out["text"] == "Done: I could not read it."
    calls = [e.data for e in events if e.type == "step.tool_call"]
    assert calls and calls[0]["tool"] == "read" and calls[0]["decision"] == "deny" and calls[0]["approved"] is False
    assert any(e.type == "step.data" for e in events)
    assert any(e.type == "step.llm" for e in events)


def test_agent_without_policy_warns(monkeypatch):
    from geenii.agent import tasks as tasks_mod
    from geenii.agent.registry import AgentSpec
    from geenii.flow.processor import agent as agent_mod
    from geenii.provider.fake.provider import FakeProvider

    provider = FakeProvider()
    provider.enqueue("ok")
    monkeypatch.setattr(
        tasks_mod, "generate_chat_completion", lambda request, **kw: provider.generate_chat_completion(request)
    )
    monkeypatch.setattr(
        agent_mod, "agent_spec", lambda name: AgentSpec(name=name, model="fake:test", tools=[], scope="global")
    )
    flow = Flow.from_dict(
        {"name": "a", "steps": [{"id": "ag", "processor": "agent", "config": {"agent": "x", "prompt": "hi"}}]}
    )
    result, events = _events(flow)
    assert result.get("ag").output["text"] == "ok"
    assert any(e.type == "run.warning" and "no tool policy" in e.data["message"] for e in events)


# --- sub-flows ---


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def test_subflow_inline(tmp_path):
    _write(
        tmp_path / "child.json",
        {
            "name": "child",
            "vars": {"suffix": "!"},
            "output": "${b.message}",
            "steps": [
                {"id": "a", "processor": "echo"},
                {
                    "id": "b",
                    "processor": "echo",
                    "depends_on": "a",
                    "config": {"message": "${input.word}${vars.suffix}"},
                },
            ],
        },
    )
    parent = _write(
        tmp_path / "parent.json",
        {
            "name": "parent",
            "steps": [
                {
                    "id": "s",
                    "processor": "flow",
                    "config": {"flow": "child.json", "input": {"word": "hi"}, "vars": {"suffix": "?"}},
                },
                {"id": "t", "processor": "flow", "config": {"flow": "missing.json"}},
            ],
        },
    )
    result, events = _events(Flow.from_file(parent), flow_path=str(parent))
    assert result.get("s").output == "hi?"
    assert result.get("t").status == "failed"
    sub = [e.data for e in events if e.type == "step.subflow" and e.step_id == "s"]
    assert sub[0]["run_id"].endswith(".s") and sub[-1]["status"] == "success"


def test_subflow_interaction_suspends_and_resumes_with_store(tmp_path):
    _write(
        tmp_path / "child.json",
        {
            "name": "child",
            "steps": [
                {"id": "c1", "processor": "echo", "config": {"message": "c1"}},
                {"id": "ok", "processor": "interaction", "depends_on": "c1", "config": {"prompt": "Go?"}},
            ],
        },
    )
    parent = _write(
        tmp_path / "parent.json",
        {"name": "parent", "steps": [{"id": "s", "processor": "flow", "config": {"flow": "child.json"}}]},
    )
    store = RunStore(tmp_path / "runs")
    runner = FlowRunner(store)
    runner.start(Flow.from_file(parent), run_id="p1", flow_path=str(parent))
    snap = store.get("p1")
    assert snap.status == "waiting"
    assert [i.id for i in snap.pending_interactions] == ["s:ok:answer"]
    child = store.get("p1.s")
    assert child.status == "waiting" and child.parent_run_id == "p1"

    assert runner.answer("p1", "s:ok:answer", True) == "resumed"
    assert store.get("p1").status == "success"
    child = store.get("p1.s")
    assert child.status == "success"
    # the child's first step wasn't run again
    assert child.attempts["c1"] == 1


def test_subflow_by_name_and_depth_limit(isolated_geenii_home):
    flows = isolated_geenii_home / ".geenii" / "flows"
    _write(
        flows / "loop.json", {"name": "loop", "steps": [{"id": "s", "processor": "flow", "config": {"flow": "loop"}}]}
    )
    result = Flow.from_file(flows / "loop.json").run()
    assert result.status == "failed"
    assert "nested more than" in json.dumps([s.error for s in result.steps])


# --- triggers ---


def test_trigger_spec_validation():
    assert TriggerSpec(cron="0 * * * *").kind == "cron"
    assert TriggerSpec(watch="~/x/*.csv").watch == ["~/x/*.csv"]
    for bad in ({}, {"cron": "nope"}, {"cron": "* * * * *", "webhook": True}, {"watch": ["x"], "secret": "S"}):
        with pytest.raises(pydantic.ValidationError):
            TriggerSpec.model_validate(bad)
    flow = Flow.from_dict(
        {"name": "t", "triggers": [{"webhook": True, "secret": "NOPE"}, {"webhook": True}], "steps": []}
    )
    diags = flow.validate(shared_services={})
    assert any(d.severity == "error" and "NOPE" in d.message for d in diags)
    assert any(d.severity == "warning" and "without a secret" in d.message for d in diags)
    assert Flow.from_dict(flow.to_dict()).triggers == flow.triggers


def _service(tmp_path, **kwargs):
    return FlowRunnerService(tmp_path / "runs", flow_dirs=[str(tmp_path / "flows")], tick=0.05, **kwargs)


def test_daemon_service_cron_and_watch_triggers(tmp_path):
    watched = tmp_path / "inbox"
    watched.mkdir()
    _write(
        tmp_path / "flows" / "timed.json",
        {
            "name": "timed",
            "triggers": [
                {"id": "every_minute", "cron": "* * * * *", "input": "tick"},
                {"watch": [str(watched / "*.csv")], "interval": 0.01},
                {"webhook": True, "enabled": False},
            ],
            "steps": [{"id": "a", "processor": "echo"}],
        },
    )
    service = _service(tmp_path)
    triggers = service.reload_triggers()
    assert sorted(t["trigger"] for t in triggers) == ["every_minute", "watch1"]

    now = datetime.now().astimezone()
    assert service.check_triggers(now) == []  # cron: schedules the next run; watch: records the files
    started = service.check_triggers(now + timedelta(minutes=2))
    assert len(started) == 1
    store = service.store()
    assert _wait_for(lambda: store.get(started[0]).status == "success")
    snap = store.get(started[0])
    assert snap.trigger == {"type": "cron", "id": "every_minute"} and snap.output == {"message": "tick"}

    (watched / "a.csv").write_text("1")
    time.sleep(0.02)
    started = service.check_triggers(now + timedelta(minutes=2))
    assert len(started) == 1
    assert _wait_for(lambda: store.get(started[0]).status == "success")
    assert store.get(started[0]).input == {"changed": [str((watched / "a.csv").resolve())]}


def test_daemon_service_queue_and_cancel(tmp_path):
    service = _service(tmp_path, max_concurrent=1, triggers=False)
    slow = Flow.from_dict(
        {"name": "slow", "steps": [{"id": "a", "processor": "execute_command", "config": {"command": "sleep 5"}}]}
    ).to_dict()
    first = service.start_run(slow, run_id="q1")
    second = service.start_run(slow, run_id="q2")
    third = service.start_run(slow, run_id="q3")
    assert [first["status"], second["status"], third["status"]] == ["running", "queued", "queued"]
    store = service.store()
    assert store.get("q2").status == "queued"
    assert [e.type for e in store.read_events("q2")] == ["run.queued"]

    assert service.cancel("q3")["result"] == "cancelled"
    assert store.get("q3").status == "cancelled"
    assert service.cancel("q1")["result"] == "cancelling"
    assert _wait_for(lambda: store.get("q1").status == "cancelled")
    assert service.drain_queue() == ["q2"]
    assert _wait_for(lambda: store.get("q2").status == "running")
    # the queued run's events continue after run.queued
    assert [e.seq for e in store.read_events("q2")][:2] == [1, 2]
    service.stop()
    assert store.get("q2").status == "cancelled"
    with pytest.raises(ValueError):
        service.start_run(slow, run_id="q1")


def test_daemon_service_start_marks_interrupted_and_purges(tmp_path):
    service = _service(tmp_path, triggers=False)
    store = service.store("someone@example.com")
    flow = Flow.from_dict({"name": "f", "steps": [{"id": "a", "processor": "echo"}]})
    FlowRunner(store).start(flow, run_id="old")
    snap = store.get("old")
    store.save_snapshot(snap.model_copy(update={"finished_at": snap.finished_at - timedelta(days=30)}))
    crashed = snap.model_copy(
        update={"context_id": "crashed", "status": "running", "pid": 999999999, "finished_at": None}
    )
    store.save_snapshot(crashed)
    result = service.start()
    try:
        assert result["interrupted"] == ["crashed"]
        assert result["purged"] == ["old"]
        assert store.get("crashed").error == "interrupted"
    finally:
        service.stop()


@register_processor("test_answered_while_suspending")
class AnsweredWhileSuspending(FlowProcessor):
    """Asks, and gets the answer delivered just as the step suspends (as when answer() races the suspend)"""

    def process(self, input_data, ctx):
        from geenii.flow.errors import FlowSuspended

        try:
            return ctx.interact(id="k", kind="approve", prompt="?")
        except FlowSuspended:
            ctx.flow.deliver_answer(f"{ctx.step_id}:k", True)
            raise
        yield  # pragma: no cover


def test_run_answered_while_suspending_resumes(tmp_path):
    flow = Flow.from_dict({"name": "race", "steps": [{"id": "a", "processor": "test_answered_while_suspending"}]})
    store = RunStore(tmp_path / "runs")
    FlowRunner(store).start(flow, run_id="race1")
    snap = store.get("race1")
    assert snap.status == "success" and snap.get("a").output is True
    assert any(e.type == "run.resumed" for e in store.read_events("race1"))

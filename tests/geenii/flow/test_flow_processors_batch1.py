"""Batch 1 of FLOWPLAN2: convert, query, template, list_files, detect_duplicate, state and webhook services"""

import json
import os
import time

import httpx
import pytest

from geenii.flow import Flow
from geenii.flow.processor.convert import parse_text, write_text
from geenii.flow.service.webhook import WebhookService, build_payload


def _run(steps, **kwargs):
    input_data = kwargs.pop("input_data", None)
    env = kwargs.pop("env", None)
    result = Flow("batch1", steps, **kwargs).run(input_data, env=env)
    return result


# --- convert ---


def test_convert_csv_to_data_and_json():
    csv_text = "name,size\na,1\nb,2\n"
    result = _run(
        [
            {"id": "parse", "processor": "convert", "config": {"from": "csv"}},
            {"id": "out", "processor": "convert", "config": {"content": "${parse.data}", "to": "json", "indent": 0}},
        ],
        input_data=csv_text,
    )
    assert result.status == "success", result.get("parse").error
    assert result.get("parse").output["data"] == [{"name": "a", "size": "1"}, {"name": "b", "size": "2"}]
    assert result.get("parse").output["text"] is None
    assert json.loads(result.get("out").output["text"]) == [{"name": "a", "size": "1"}, {"name": "b", "size": "2"}]


def test_convert_auto_and_formats():
    assert parse_text('{"a": 1}', "auto") == {"a": 1}
    assert parse_text("a: 1\nb: [x]\n", "auto") == {"a": 1, "b": ["x"]}
    assert parse_text("a = 1\n", "toml") == {"a": 1}
    assert parse_text("x\ny\n", "lines") == ["x", "y"]
    assert parse_text("1\t2\n3\t4\n", "tsv", header=False) == [["1", "2"], ["3", "4"]]
    assert write_text([{"a": 1}, {"b": 2}], "csv") == "a,b\n1,\n,2\n"
    assert write_text([[1, 2]], "csv", delimiter=";") == "1;2\n"
    assert write_text(["x", "y"], "lines") == "x\ny\n"
    assert write_text({"a": 1}, "yaml") == "a: 1\n"
    with pytest.raises(ValueError, match="TOML needs a mapping"):
        write_text([1], "toml")


def test_convert_rejects_parsing_data():
    result = _run([{"id": "c", "processor": "convert", "config": {"content": {"a": 1}, "from": "json"}}])
    assert "expected text" in result.get("c").error


# --- query ---


def test_query_single_and_named_expressions():
    issues = [{"title": "A", "state": "open"}, {"title": "B", "state": "closed"}, {"title": "C", "state": "open"}]
    result = _run(
        [
            {"id": "one", "processor": "query", "config": {"expression": "[?state=='open'].title"}},
            {
                "id": "many",
                "processor": "query",
                "config": {"data": "${input}", "expression": {"count": "length(@)", "first": "[0].title"}},
            },
        ],
        input_data=issues,
    )
    assert result.status == "success", result.get("many").error
    assert result.get("one").output == ["A", "C"]
    assert result.get("many").output == {"count": 3, "first": "A"}


def test_query_invalid_expression_is_a_validation_error():
    flow = Flow("f", [{"id": "q", "processor": "query", "config": {"expression": "[?"}}])
    errors = [d.message for d in flow.validate(shared_services={}) if d.severity == "error"]
    assert any("invalid JMESPath" in m for m in errors), errors


# --- template ---


def test_template_inline_values_input_vars(tmp_path):
    tpl = tmp_path / "notes.j2"
    tpl.write_text("{{ vars.project }}: {{ input | length }} items\n")
    result = _run(
        [
            {
                "id": "inline",
                "processor": "template",
                "config": {
                    "template": "{% for r in releases %}- {{ r.name }}\n{% endfor %}",
                    "values": {"releases": [{"name": "v1"}, {"name": "v2"}]},
                },
            },
            {"id": "file", "processor": "template", "config": {"template_file": str(tpl)}},
        ],
        input_data=[1, 2, 3],
        variables={"project": "geenii"},
    )
    assert result.status == "success", result.get("inline").error or result.get("file").error
    assert result.get("inline").output == {"text": "- v1\n- v2\n"}
    assert result.get("file").output == {"text": "geenii: 3 items\n"}


def test_template_strict_and_sandbox():
    steps = [
        {"id": "strict", "processor": "template", "config": {"template": "{{ missing }}"}, "on_error": "continue"},
        {"id": "lax", "processor": "template", "config": {"template": "[{{ missing }}]", "strict": False}},
        {
            "id": "sandbox",
            "processor": "template",
            "config": {"template": "{{ ''.__class__.__mro__ }}"},
            "on_error": "continue",
        },
    ]
    result = _run(steps)
    assert "'missing' is undefined" in result.get("strict").error
    assert result.get("lax").output == {"text": "[]"}
    assert "unsafe" in result.get("sandbox").error


def test_template_needs_one_source():
    flow = Flow("f", [{"id": "t", "processor": "template", "config": {}}])
    errors = [d.message for d in flow.validate(shared_services={}) if d.severity == "error"]
    assert any("either template or template_file" in m for m in errors), errors


# --- list_files ---


def test_list_files_filters_and_sorts(tmp_path):
    (tmp_path / "a.csv").write_text("12345")
    (tmp_path / "b.csv").write_text("1")
    (tmp_path / "c.txt").write_text("x")
    (tmp_path / ".hidden.csv").write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "d.csv").write_text("123")
    old = time.time() - 3600
    os.utime(tmp_path / "b.csv", (old, old))

    def names(config):
        result = _run([{"id": "ls", "processor": "list_files", "config": {"path": str(tmp_path), **config}}])
        assert result.status == "success", result.get("ls").error
        return [f["name"] for f in result.get("ls").output["files"]]

    assert names({"pattern": "*.csv"}) == ["a.csv", "b.csv"]
    assert names({"pattern": "*.csv", "recursive": True}) == ["a.csv", "b.csv", "d.csv"]
    assert names({"pattern": "*.csv", "include_hidden": True}) == [".hidden.csv", "a.csv", "b.csv"]
    assert names({"pattern": "*.csv", "min_age": "30m"}) == ["b.csv"]
    assert names({"pattern": "*.csv", "max_age": "30m"}) == ["a.csv"]
    assert names({"pattern": "*.csv", "recursive": True, "sort": "-size", "limit": 2}) == ["a.csv", "d.csv"]
    assert names({"pattern": "*", "include_dirs": True, "min_size": 2}) == ["a.csv"]
    assert "sub" in names({"pattern": "*", "include_dirs": True})


def test_list_files_output_and_missing_dir(tmp_path):
    (tmp_path / "a.txt").write_text("hi")
    result = _run(
        [
            {"id": "ls", "processor": "list_files", "config": {"path": str(tmp_path)}},
            {"id": "missing", "processor": "list_files", "config": {"path": str(tmp_path / "nope")}},
        ]
    )
    out = result.get("ls").output
    assert out["count"] == 1
    assert out["files"][0]["path"] == str(tmp_path / "a.txt")
    assert out["files"][0]["size"] == 2
    assert out["files"][0]["modified"].endswith("+00:00")
    assert "Not a directory" in result.get("missing").error


# --- state service and detect_duplicate ---


def test_state_service_methods(tmp_path):
    db = str(tmp_path / "state.db")
    steps = [
        {"id": "set", "processor": "service_call", "config": {"service": "s", "method": "set", "args": {"key": "k", "value": {"n": 1}}}},
        {"id": "get", "processor": "service_call", "config": {"service": "s", "method": "get", "args": {"key": "k"}}, "depends_on": "set"},
        {"id": "pia", "processor": "service_call", "config": {"service": "s", "method": "put_if_absent", "args": {"key": "k", "value": 2}}, "depends_on": "get"},
        {"id": "tmp", "processor": "service_call", "config": {"service": "s", "method": "set", "args": {"key": "gone", "value": 1, "ttl": -1}}, "depends_on": "pia"},
        {"id": "keys", "processor": "service_call", "config": {"service": "s", "method": "keys"}, "depends_on": "tmp"},
        {"id": "del", "processor": "service_call", "config": {"service": "s", "method": "delete", "args": {"key": "k"}}, "depends_on": "keys"},
        {"id": "default", "processor": "service_call", "config": {"service": "s", "method": "get", "args": {"key": "k", "default": "none"}}, "depends_on": "del"},
    ]  # fmt: skip
    result = _run(steps, services={"s": {"type": "state", "config": {"path": db}}})
    assert result.status == "success", [r.error for r in result.results.values() if r.error]
    outputs = {k: result.get(k).output for k in ("get", "pia", "keys", "del", "default")}
    assert outputs == {"get": {"n": 1}, "pia": False, "keys": ["k"], "del": True, "default": "none"}
    # kept between runs, scoped by namespace (default: the flow name)
    again = Flow(
        "batch1",
        [{"id": "get", "processor": "service_call", "config": {"service": "s", "method": "get", "args": {"key": "x"}}}],
        services={"s": {"type": "state", "config": {"path": db}}},
    )
    set_x = Flow(
        "other",
        [{"id": "set", "processor": "service_call", "config": {"service": "s", "method": "set", "args": {"key": "x", "value": 1}}}],
        services={"s": {"type": "state", "config": {"path": db}}},
    )  # fmt: skip
    set_x.run()
    assert again.run().get("get").output is None


def test_detect_duplicate_across_runs(isolated_geenii_home):
    def run(items, **config):
        flow = Flow(
            "dedup",
            [{"id": "d", "processor": "detect_duplicate", "config": {"key": "id", **config}}],
        )
        result = flow.run(items)
        assert result.status == "success", result.get("d").error
        return result.get("d").output

    first = run([{"id": 1}, {"id": 2}, {"id": 2, "dup": True}])
    assert [i["id"] for i in first["new"]] == [1, 2]
    assert first["duplicate_count"] == 1
    check = run([{"id": 2}, {"id": 3}], remember=False)
    assert (check["new_count"], check["duplicate_count"]) == (1, 1)
    second = run([{"id": 2}, {"id": 3}])
    assert second["new"] == [{"id": 3}]  # the check didn't remember 3
    other_cache = run([{"id": 1}], cache_id="elsewhere")
    assert other_cache["new_count"] == 1
    assert (isolated_geenii_home / ".geenii" / "flow-state.db").is_file()


def test_detect_duplicate_with_service_and_ttl(tmp_path):
    services = {"seen": {"type": "state", "config": {"path": str(tmp_path / "s.db"), "namespace": "shared"}}}
    steps = [{"id": "d", "processor": "detect_duplicate", "config": {"service": "seen", "ttl": "1s"}}]
    assert Flow("a", steps, services=services).run(["x"]).get("d").output["new"] == ["x"]
    assert Flow("b", steps, services=services).run(["x"]).get("d").output["duplicates"] == ["x"]
    time.sleep(1.1)
    assert Flow("a", steps, services=services).run(["x"]).get("d").output["new"] == ["x"]


# --- webhook service ---


def test_webhook_payloads():
    assert build_payload("slack", "hi", "T") == {"text": "*T*\nhi"}
    assert build_payload("discord", "hi", data={"a": 1}) == {"content": 'hi\n```json\n{\n  "a": 1\n}\n```'}
    assert build_payload("teams", "hi", "T")["title"] == "T"
    assert build_payload("json", "hi", "T", [1]) == {"title": "T", "text": "hi", "data": [1]}


def test_webhook_service_send_and_errors(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), json.loads(request.content)))
        return httpx.Response(500 if request.url.path == "/fail" else 200, text="ok")

    monkeypatch.setattr(WebhookService, "transport", httpx.MockTransport(handler))
    result = _run(
        [
            {
                "id": "send",
                "processor": "service_call",
                "config": {"service": "chat", "method": "send", "args": {"text": "Built", "title": "CI"}},
            },
            {
                "id": "fail",
                "processor": "service_call",
                "config": {"service": "bad", "method": "post", "args": {"json": {"x": 1}}},
                "on_error": "continue",
            },
        ],
        secrets={"HOOK": {}},
        services={
            "chat": {"type": "webhook", "config": {"url": "${secrets.HOOK}", "format": "slack"}},
            "bad": {"type": "webhook", "config": {"url": "https://hooks.example/fail"}},
        },
        env={"HOOK": "https://hooks.example/T123"},
    )
    assert result.get("send").output == {"status": 200, "text": "ok"}
    assert calls[0] == ("https://hooks.example/T123", {"text": "*CI*\nBuilt"})
    assert "HTTP 500" in result.get("fail").error

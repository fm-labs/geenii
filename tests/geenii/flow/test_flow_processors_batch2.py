"""Batch 2 of FLOWPLAN2: validate, hash, fail, file_ops, archive, wait, database service"""

import hashlib
import io
import tarfile
import threading
import time
import zipfile

import httpx
import pytest

from geenii.flow import Flow
from geenii.flow.duration import to_seconds
from geenii.flow.processor.wait import WaitProcessor


def _run(steps, input_data=None, **kwargs):
    return Flow("batch2", steps, **kwargs).run(input_data)


def _errors(steps, **kwargs):
    flow = Flow("f", steps, **kwargs)
    return [d.message for d in flow.validate(shared_services={}) if d.severity == "error"]


def test_to_seconds():
    assert to_seconds(None) is None
    assert to_seconds(5) == 5.0
    assert to_seconds("30") == 30.0
    assert to_seconds("1.5m") == 90.0
    assert to_seconds("2d") == 172800.0
    with pytest.raises(ValueError, match="Invalid duration"):
        to_seconds("soon")


# --- validate ---

SCHEMA = {
    "type": "object",
    "required": ["name"],
    "properties": {"name": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}},
}


def test_validate_passes_fails_and_reports(tmp_path):
    (tmp_path / "schema.yaml").write_text("type: array\nitems: {type: integer}\n")
    result = _run(
        [
            {"id": "ok", "processor": "validate", "config": {"data": {"name": "x"}, "schema": SCHEMA}},
            {
                "id": "bad",
                "processor": "validate",
                "config": {"data": {"tags": ["a", 1]}, "schema": SCHEMA},
                "on_error": "continue",
            },
            {
                "id": "report",
                "processor": "validate",
                "config": {"data": {"tags": [1]}, "schema": SCHEMA, "fail": False},
            },
            {
                "id": "file",
                "processor": "validate",
                "config": {"data": [1, 2], "schema_file": str(tmp_path / "schema.yaml")},
            },
        ]
    )
    assert result.get("ok").output == {"valid": True, "errors": [], "data": {"name": "x"}}
    assert "2 validation error(s)" in result.get("bad").error
    assert "$.tags[1]: 1 is not of type 'string'" in result.get("bad").error
    report = result.get("report").output
    assert report["valid"] is False
    assert [e["path"] for e in report["errors"]] == ["$", "$.tags[0]"]
    assert result.get("file").output["valid"] is True


def test_validate_config_errors():
    assert any(
        "either schema or schema_file" in m for m in _errors([{"id": "v", "processor": "validate", "config": {}}])
    )
    bad_schema = [{"id": "v", "processor": "validate", "config": {"schema": {"type": "nope"}}}]
    assert any("invalid JSON Schema" in m for m in _errors(bad_schema))


# --- hash ---


def test_hash_file_text_and_data(tmp_path):
    f = tmp_path / "f.bin"
    f.write_bytes(b"hello")
    result = _run(
        [
            {"id": "file", "processor": "hash", "config": {"path": str(f)}},
            {"id": "text", "processor": "hash", "config": {"content": "hello", "algorithm": "md5"}},
            {"id": "d1", "processor": "hash", "config": {"content": {"b": 1, "a": 2}}},
            {"id": "d2", "processor": "hash", "config": {"content": {"a": 2, "b": 1}}},
        ]
    )
    sha = hashlib.sha256(b"hello").hexdigest()
    assert result.get("file").output == {"algorithm": "sha256", "hash": sha, "size": 5, "path": str(f)}
    assert result.get("text").output["hash"] == hashlib.md5(b"hello").hexdigest()
    assert result.get("d1").output["hash"] == result.get("d2").output["hash"]


# --- fail ---


def test_fail_with_when():
    result = _run(
        [
            {"id": "count", "processor": "transform", "config": {"value": 0}},
            {
                "id": "guard",
                "processor": "fail",
                "config": {"message": "Nothing found (${count})"},
                "when": "${count} == 0",
                "depends_on": "count",
            },
            {"id": "after", "processor": "echo", "depends_on": "guard"},
        ]
    )
    assert result.status == "failed"
    assert result.get("guard").error.endswith("Nothing found (0)")
    skipped = _run(
        [
            {"id": "count", "processor": "transform", "config": {"value": 3}},
            {"id": "guard", "processor": "fail", "when": "${count} == 0", "depends_on": "count"},
        ]
    )
    assert skipped.status == "success"
    assert skipped.get("guard").status == "skipped"


# --- file_ops ---


def test_file_ops_copy_move_conflicts(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("A")
    out = tmp_path / "out"

    def op(**config):
        result = _run([{"id": "op", "processor": "file_ops", "config": config, "on_error": "continue"}])
        step = result.get("op")
        return step.output, step.error

    output, error = op(operation="copy", source=str(src), destination=f"{out}/")
    assert error is None and output["count"] == 1
    assert (out / "a.txt").read_text() == "A"
    _, error = op(operation="copy", source=str(src), destination=str(out / "a.txt"))
    assert "exists" in error
    output, _ = op(operation="copy", source=str(src), destination=str(out), conflict="skip")
    assert output["results"][0]["status"] == "skipped"
    output, _ = op(operation="copy", source=str(src), destination=str(out), conflict="rename")
    assert output["results"][0]["destination"] == str(out / "a_1.txt")
    src.write_text("B")
    op(operation="copy", source=str(src), destination=str(out), conflict="replace")
    assert (out / "a.txt").read_text() == "B"
    output, _ = op(operation="move", source=str(src), destination=str(tmp_path / "moved.txt"))
    assert not src.exists() and (tmp_path / "moved.txt").read_text() == "B"
    # a directory, and several sources go into the destination directory
    op(operation="copy", source=str(out), destination=str(tmp_path / "out2"))
    assert sorted(p.name for p in (tmp_path / "out2").iterdir()) == ["a.txt", "a_1.txt"]
    op(operation="copy", source=[str(out / "a.txt"), str(out / "a_1.txt")], destination=str(tmp_path / "many"))
    assert sorted(p.name for p in (tmp_path / "many").iterdir()) == ["a.txt", "a_1.txt"]


def test_file_ops_delete_and_mkdir(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    (d / "x").write_text("x")

    def op(**config):
        result = _run([{"id": "op", "processor": "file_ops", "config": config, "on_error": "continue"}])
        return result.get("op").output, result.get("op").error

    _, error = op(operation="delete", source=str(d))
    assert "set recursive: true" in error
    output, _ = op(operation="delete", source=str(d), recursive=True)
    assert output["count"] == 1 and not d.exists()
    _, error = op(operation="delete", source=str(d))
    assert "No such file" in error
    output, _ = op(operation="delete", source=str(d), missing_ok=True)
    assert output["results"][0]["status"] == "missing"
    output, _ = op(operation="mkdir", source=str(tmp_path / "new" / "deep"))
    assert output["count"] == 1 and (tmp_path / "new" / "deep").is_dir()
    output, _ = op(operation="mkdir", source=str(tmp_path / "new" / "deep"))
    assert output["results"][0]["status"] == "skipped"
    _, error = op(operation="delete", source="/", recursive=True)
    assert "Refusing" in error
    assert any(
        "needs a destination" in m
        for m in _errors([{"id": "o", "processor": "file_ops", "config": {"operation": "copy", "source": "a"}}])
    )


# --- archive ---


@pytest.mark.parametrize("name", ["out.zip", "out.tar.gz", "out.tar"])
def test_archive_pack_and_unpack(tmp_path, name):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("A")
    (src / "sub" / "b.txt").write_text("B")
    (tmp_path / "top.txt").write_text("T")
    archive = tmp_path / name
    result = _run(
        [
            {
                "id": "pack",
                "processor": "archive",
                "config": {
                    "operation": "pack",
                    "archive": str(archive),
                    "sources": [str(src), str(tmp_path / "top.txt")],
                },
            },
            {
                "id": "unpack",
                "processor": "archive",
                "config": {"operation": "unpack", "archive": str(archive), "destination": str(tmp_path / "x")},
                "depends_on": "pack",
            },
            {
                "id": "again",
                "processor": "archive",
                "config": {"operation": "pack", "archive": str(archive), "sources": str(src)},
                "depends_on": "unpack",
                "on_error": "continue",
            },
        ]
    )
    assert result.get("pack").output["files"] == ["src/a.txt", "src/sub/b.txt", "top.txt"]
    assert sorted(result.get("unpack").output["files"]) == ["src/a.txt", "src/sub/b.txt", "top.txt"]
    assert (tmp_path / "x" / "src" / "sub" / "b.txt").read_text() == "B"
    assert "set overwrite: true" in result.get("again").error


def test_archive_refuses_path_traversal(tmp_path):
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as z:
        z.writestr("../evil.txt", "x")
    bad_tar = tmp_path / "bad.tar"
    with tarfile.open(bad_tar, "w") as t:
        info = tarfile.TarInfo("../evil.txt")
        info.size = 1
        t.addfile(info, io.BytesIO(b"x"))
    for archive in (bad_zip, bad_tar):
        result = _run(
            [
                {
                    "id": "u",
                    "processor": "archive",
                    "config": {"operation": "unpack", "archive": str(archive), "destination": str(tmp_path / "x")},
                }
            ]
        )
        assert "outside" in result.get("u").error
    assert not (tmp_path / "evil.txt").exists()


# --- wait ---


def test_wait_duration_and_file(tmp_path):
    target = tmp_path / "ready"
    threading.Timer(0.3, target.write_text, args=("ok",)).start()
    result = _run(
        [
            {"id": "sleep", "processor": "wait", "config": {"duration": "0.1"}},
            {"id": "file", "processor": "wait", "config": {"file": str(target), "interval": 0.1, "timeout": 5}},
            {
                "id": "gone",
                "processor": "wait",
                "config": {"file": str(target), "file_exists": False, "interval": 0.1, "timeout": 0.3},
                "depends_on": "file",
                "on_error": "continue",
            },
        ]
    )
    assert result.get("sleep").output["waited"] >= 0.1
    assert result.get("file").output["checks"] >= 2
    assert "Gave up waiting" in result.get("gone").error


def test_wait_url(monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200 if len(calls) >= 3 else 503)

    monkeypatch.setattr(WaitProcessor, "transport", httpx.MockTransport(handler))
    result = _run(
        [{"id": "w", "processor": "wait", "config": {"url": "http://svc/health", "interval": 0.05, "timeout": 5}}]
    )
    assert result.get("w").output["checks"] == 3
    assert result.get("w").output["status"] == 200
    calls.clear()
    result = _run(
        [{"id": "w", "processor": "wait", "config": {"url": "http://svc/health", "status": [503], "interval": 0.05}}]
    )
    assert result.get("w").output == {"waited": result.get("w").output["waited"], "checks": 1, "status": 503}


def test_wait_config_errors_and_cancel():
    assert any("exactly one of" in m for m in _errors([{"id": "w", "processor": "wait", "config": {}}]))
    assert any(
        "interval must be more than 0" in m
        for m in _errors([{"id": "w", "processor": "wait", "config": {"file": "x", "interval": 0}}])
    )
    start = time.monotonic()
    result = _run([{"id": "w", "processor": "wait", "config": {"duration": "10s"}, "timeout": 0.3}])
    assert result.get("w").status == "failed"
    assert time.monotonic() - start < 3


# --- database service ---


def test_database_sqlite(tmp_path):
    db = f"sqlite:///{tmp_path / 'app.db'}"

    def call(method, **args):
        return {"processor": "service_call", "config": {"service": "db", "method": method, "args": args}}

    steps = [
        {"id": "create", **call("execute", sql="CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT, size REAL)")},
        {"id": "insert", **call("insert_rows", table="items", rows=[{"name": "a", "size": 1.5}, {"name": "b"}]), "depends_on": "create"},
        {"id": "one", **call("execute", sql="INSERT INTO items (name) VALUES (?)", params=["c"]), "depends_on": "insert"},
        {"id": "select", **call("query", sql="SELECT name, size FROM items WHERE id > :min ORDER BY id", params={"min": 0}), "depends_on": "one"},
        {"id": "bad_table", **call("insert_rows", table="items; DROP TABLE items", rows=[{"name": "x"}]), "depends_on": "select", "on_error": "continue"},
    ]  # fmt: skip
    result = _run(steps, services={"db": {"type": "database", "config": {"url": db}}})
    assert result.get("insert").output == {"count": 2}
    assert result.get("one").output["rowcount"] == 1
    assert result.get("select").output == [
        {"name": "a", "size": 1.5},
        {"name": "b", "size": None},
        {"name": "c", "size": None},
    ]
    assert "Invalid table or column name" in result.get("bad_table").error
    # read only
    ro = _run(
        [
            {"id": "count", **call("query", sql="SELECT count(*) AS n FROM items")},
            {"id": "write", **call("execute", sql="DELETE FROM items"), "on_error": "continue"},
        ],
        services={"db": {"type": "database", "config": {"url": db, "read_only": True}}},
    )
    assert ro.get("count").output == [{"n": 3}]
    assert "readonly" in ro.get("write").error.replace(" ", "").lower()


def test_database_config():
    bad = [
        {"id": "q", "processor": "service_call", "config": {"service": "db", "method": "query", "args": {"sql": "x"}}}
    ]
    result = _run(bad, services={"db": {"type": "database", "config": {"url": "mysql://h/db"}}})
    assert "sqlite:/// or postgresql://" in result.get("q").error

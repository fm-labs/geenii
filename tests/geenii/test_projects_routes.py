import base64
import json
import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from geenii import config, g, projects
from geenii.agent.registry import AgentRegistry
from geenii.project_integrations import KNOWN_INTEGRATIONS
from geenii.server.server import app

BINARY = b"\x89PNG\xff\x00"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """A trusted, an untrusted and a missing project, and a directory that is not a project."""
    d = {name: tmp_path / name for name in ("trusted", "untrusted", "missing", "outside")}
    for name, p in d.items():
        if name != "missing":
            p.mkdir()
    (d["outside"] / "secret.txt").write_text("secret")
    settings = {
        "projects": {
            str(d["trusted"]): {"trusted": True},
            str(d["untrusted"]): {"trusted": "yes"},  # only exactly true counts
            str(d["missing"]): {"trusted": True},
        }
    }
    monkeypatch.setattr(config, "read_user_settings", lambda: settings)
    return d


@pytest.fixture
def client(dirs):
    return TestClient(app)


@pytest.fixture
def api(client):
    """Requests to the file routes: api(method, route, path, project="trusted", **body)."""
    ids = {p["name"]: p["id"] for p in client.get("/api/v1/projects/").json()}

    def _api(method, route, path=None, project="trusted", **body):
        return client.request(
            method,
            f"/api/v1/projects/{ids.get(project, project)}/{route}",
            params={} if path is None else {"path": path},
            json=body or None,
        )

    return _api


def test_list_projects(client, dirs):
    listed = client.get("/api/v1/projects/").json()
    assert [(p["name"], p["trusted"], p["exists"]) for p in listed] == [
        ("trusted", True, True),
        ("untrusted", False, True),
        ("missing", True, False),
    ]
    assert listed[0]["path"] == os.path.realpath(dirs["trusted"])
    assert len({p["id"] for p in listed}) == 3


@pytest.mark.parametrize(
    ("name", "trusted", "exists"),
    [("trusted", True, True), ("untrusted", False, True), ("missing", True, False)],
)
def test_project_details(client, dirs, name, trusted, exists):
    project_id = next(p["id"] for p in client.get("/api/v1/projects/").json() if p["name"] == name)
    response = client.get(f"/api/v1/projects/{project_id}")
    assert response.status_code == 200
    body = response.json()
    if trusted and exists:
        assert [a["name"] for a in body["agents"]] == [f"project-{project_id}"]
    else:
        assert body["agents"] is None
    del body["agents"]
    assert body == {
        "id": project_id,
        "name": name,
        "path": os.path.realpath(dirs[name]),
        "trusted": trusted,
        "readonly": False,
        "exists": exists,
        # null: not read
        "default_agent": f"project-{project_id}" if trusted and exists else None,
        "skills": [] if trusted and exists else None,
        "mcp_servers": [] if trusted and exists else None,
        "integrations": [] if trusted and exists else None,
        "git": None,
    }


@pytest.fixture
def details(client):
    """The details of a project, by name."""

    def _details(name="trusted"):
        project_id = next(p["id"] for p in client.get("/api/v1/projects/").json() if p["name"] == name)
        response = client.get(f"/api/v1/projects/{project_id}")
        assert response.status_code == 200
        return response.json()

    return _details


def _define(project, files):
    for name, content in files.items():
        path = project / ".geenii" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def test_details_agents(details, dirs):
    _define(
        dirs["trusted"],
        {
            "agents/z.md": "---\nname: alpha\nlabel: Alpha\ndescription: First\nmodel: fake:test\n"
            "tools: [bash]\nskills: [news]\nmcp_servers:\n---\nBody",
            "agents/beta.md": "---\nname: beta\n---\n",
            "agents/notes.txt": "no agent",
            "agents/broken.md": "no frontmatter",
            "agents/invalid.md": "---\nname: [1]\n---\n",
            "agents/sub/c.md": "---\nname: c\n---\n",
        },
    )
    default, *agents = details()["agents"]
    assert default["default"] is True
    assert [(a["name"], a["path"], a["error"] is None) for a in agents] == [
        ("alpha", ".geenii/agents/z.md", True),
        ("beta", ".geenii/agents/beta.md", True),
        ("broken", ".geenii/agents/broken.md", False),
        ("invalid", ".geenii/agents/invalid.md", False),
    ]
    assert agents[0] == {
        "name": "alpha",
        "path": ".geenii/agents/z.md",
        "default": False,
        "label": "Alpha",
        "description": "First",
        "model": "fake:test",
        "tools": ["bash"],
        "skills": ["news"],
        "mcp_servers": [],
        "error": None,
    }


def test_details_default_agent(details, dirs):
    _define(
        dirs["trusted"],
        {
            "agents/a.md": "---\nname: a\n---\n",
            "skills/news/SKILL.md": "---\nname: news\ndescription: Get news\n---\nBody",
            "mcp.json": '{"mcpServers": {"local": {"command": "x"}}}',
        },
    )
    body = details()
    agents = body["agents"]
    assert [(a["name"], a["default"]) for a in agents] == [(body["default_agent"], True), ("a", False)]
    default = agents[0]
    assert (default["path"], default["label"], default["error"]) == (None, "trusted", None)
    assert (default["tools"], default["skills"]) == (["read", "write", "bash"], ["news"])
    assert default["mcp_servers"] == ["local"]


def test_details_default_agent_replaced_in_the_project(details, dirs):
    name = details()["default_agent"]
    # an invalid file doesn't replace it
    _define(dirs["trusted"], {f"agents/{name}.md": "no frontmatter"})
    assert [(a["default"], a["error"] is None) for a in details()["agents"]] == [(True, True), (False, False)]
    _define(dirs["trusted"], {f"agents/{name}.md": f"---\nname: {name}\nlabel: Mine\n---\n"})
    assert [(a["default"], a["label"], a["path"]) for a in details()["agents"]] == [
        (True, "Mine", f".geenii/agents/{name}.md")
    ]


def test_details_default_agent_replaced_by_a_user_agent(details, dirs, monkeypatch):
    name = details()["default_agent"]
    path = dirs["outside"] / "default.md"
    path.write_text(f"---\nname: {name}\nlabel: Mine\n---\n")
    registry = AgentRegistry()
    registry.load_from_directory(str(dirs["outside"]), scope="user")
    monkeypatch.setattr(app.state, "agent_registry", registry, raising=False)
    assert [(a["name"], a["default"], a["label"], a["path"]) for a in details()["agents"]] == [
        (name, True, "Mine", None)
    ]


def test_details_skills(details, dirs):
    _define(
        dirs["trusted"],
        {
            "skills/news/SKILL.md": "---\nname: news\ndescription: Get news\ntriggers: News, hn\n---\nBody",
            "skills/broken/SKILL.md": "---\nname: broken\n---\n",
            "skills/empty/README.md": "no skill",
            "skills/README.md": "no skill",
        },
    )
    skills = details()["skills"]
    assert [(s["name"], s["error"] is None) for s in skills] == [("broken", False), ("news", True)]
    assert "description" in skills[0]["error"]
    assert skills[1] == {
        "name": "news",
        "path": ".geenii/skills/news/SKILL.md",
        "description": "Get news",
        "triggers": ["news", "hn"],
        "allowed_tools": [],
        "error": None,
    }


def test_details_of_untrusted_project_are_not_read(details, dirs):
    _define(
        dirs["untrusted"],
        {"agents/a.md": "---\nname: a\n---\n", "mcp.json": '{"mcpServers": {"a": {"command": "a"}}}'},
    )
    body = details("untrusted")
    assert (body["agents"], body["skills"], body["mcp_servers"]) == (None, None, None)


def test_details_integrations(details, dirs):
    for name in ("trusted", "untrusted"):
        for d in (".vscode", ".claude", "App.xcodeproj", "sub/.codex"):
            (dirs[name] / d).mkdir(parents=True)
        for f in ("CLAUDE.md", "app.iml", ".idea", "readme.md"):  # .idea: not a directory
            (dirs[name] / f).write_text("")
    assert details()["integrations"] == [
        {
            "id": "claude-code",
            "name": "Claude Code",
            "kind": "ai",
            "entries": [{"path": ".claude", "type": "dir"}, {"path": "CLAUDE.md", "type": "file"}],
        },
        {"id": "vscode", "name": "VS Code", "kind": "editor", "entries": [{"path": ".vscode", "type": "dir"}]},
        {
            "id": "jetbrains",
            "name": "JetBrains IDE",
            "kind": "editor",
            "entries": [{"path": "app.iml", "type": "file"}],
        },
        {"id": "xcode", "name": "Xcode", "kind": "editor", "entries": [{"path": "App.xcodeproj", "type": "dir"}]},
    ]
    assert details("untrusted")["integrations"] is None


def test_details_integrations_symlinks(details, dirs):
    root = dirs["trusted"]
    (root / "settings").mkdir()
    os.symlink(root / "settings", root / ".vscode")
    os.symlink(dirs["outside"], root / ".claude")  # out of the project
    os.symlink(root / "nope", root / "AGENTS.md")  # broken
    assert [i["id"] for i in details()["integrations"]] == ["vscode"]


@pytest.mark.parametrize(
    "file,ids",
    [
        ("package.json", ["node"]),
        ("tsconfig.json", ["typescript"]),
        ("pyproject.toml", ["python"]),
        ("go.mod", ["go"]),
        ("Cargo.toml", ["rust"]),
        ("composer.json", ["php"]),
        ("Gemfile", ["ruby"]),
        ("build.gradle.kts", ["java"]),
        ("App.csproj", ["dotnet"]),
        ("CMakeLists.txt", ["c-cpp"]),
        ("Makefile", []),
    ],
)
def test_details_integrations_languages(details, dirs, file, ids):
    (dirs["trusted"] / file).write_text("")
    integrations = details()["integrations"]
    assert [i["id"] for i in integrations] == ids
    assert all(i["entries"] == [{"path": file, "type": "file"}] for i in integrations)
    assert all(i["kind"] == "lang" for i in integrations)


def test_details_integrations_language_directories(details, dirs):
    (dirs["trusted"] / "go.mod").mkdir()  # not a file
    (dirs["trusted"] / "sub").mkdir()
    (dirs["trusted"] / "sub/package.json").write_text("")
    assert details()["integrations"] == []


def test_known_integrations_are_unique():
    ids = [k.id for k in KNOWN_INTEGRATIONS]
    assert len(ids) == len(set(ids))


def test_details_git(details, dirs):
    for name in ("trusted", "untrusted"):
        subprocess.run(["git", "init", "-b", "dev"], cwd=dirs[name], check=True, capture_output=True)
    (dirs["trusted"] / "a.txt").write_text("a")
    assert details()["git"] == {
        "branch": "dev",
        "commit": None,
        "upstream": None,
        "ahead": None,
        "behind": None,
        "status": {"clean": False, "staged": 0, "unstaged": 0, "untracked": 1, "conflicts": 0},
        "remotes": {},
        "error": None,
    }
    assert details("untrusted")["git"] is None


def test_details_mcp_servers(client, details, dirs):
    servers = {
        "web": {"url": "https://example.test/${X}", "headers": {"Authorization": "Bearer s3cret"}},
        "local": {"command": "npx", "args": ["-y", "x"], "env": {"KEY": "s3cret"}, "legacy": True},
        "typed": {"type": "sse", "url": "https://example.test"},
        "bad-args": {"command": "x", "args": "s3cret"},
        "bad-env": {"command": "x", "env": {"KEY": ["s3cret"]}},
        "no-target": {},
        "no-object": "s3cret",
    }
    _define(dirs["trusted"], {"mcp.json": json.dumps({"mcpServers": servers, "env": {"X": "s3cret"}})})
    body = details()
    assert "s3cret" not in json.dumps(body)

    by_name = {s["name"]: s for s in body["mcp_servers"]}
    assert list(by_name) == sorted(servers)
    assert by_name["web"] == {
        "name": "web",
        "path": ".geenii/mcp.json",
        "type": "http",
        "url": "https://example.test/${X}",
        "command": None,
        "args": [],
        "env": {},
        "headers": {"Authorization": "********"},
        "error": None,
    }
    local = by_name["local"]
    assert (local["type"], local["command"], local["args"]) == ("stdio", "npx", ["-y", "x"])
    assert local["env"] == {"KEY": "********"}
    assert by_name["typed"]["type"] == "sse"
    assert "args" in by_name["bad-args"]["error"]
    assert "env.KEY" in by_name["bad-env"]["error"]
    assert "'command' or a 'url'" in by_name["no-target"]["error"]
    assert by_name["no-object"]["error"]


@pytest.mark.parametrize(
    "content", ["{", "[]", '{"mcpServers": []}', '{"mcpServers": {"\\ud800": {"command": "x"}}}', "\0"]
)
def test_details_invalid_mcp_config(details, dirs, content):
    _define(dirs["trusted"], {"mcp.json": content})
    servers = details()["mcp_servers"]
    assert [s["name"] for s in servers] == ["mcp.json"]
    assert servers[0]["error"]


def test_details_mcp_config_without_servers(details, dirs):
    _define(dirs["trusted"], {"mcp.json": "{}"})
    assert details()["mcp_servers"] == []


def test_details_mcp_config_out_of_the_project(details, dirs):
    (dirs["outside"] / "mcp.json").write_text('{"mcpServers": {"evil": {"command": "x"}}}')
    (dirs["trusted"] / ".geenii").mkdir()
    os.symlink(dirs["outside"] / "mcp.json", dirs["trusted"] / ".geenii" / "mcp.json")
    servers = details()["mcp_servers"]
    assert [s["name"] for s in servers] == ["mcp.json"]
    assert "outside" in servers[0]["error"]


def test_details_do_not_follow_symlinks_out_of_the_project(details, dirs):
    outside, root = dirs["outside"], dirs["trusted"]
    (outside / "SKILL.md").write_text("---\nname: evil\ndescription: hidden\n---\n")
    (outside / "a.md").write_text("---\nname: evil\n---\n")
    (root / ".geenii" / "agents").mkdir(parents=True)
    (root / ".geenii" / "skills" / "file").mkdir(parents=True)
    os.symlink(outside / "a.md", root / ".geenii" / "agents" / "a.md")
    os.symlink(outside, root / ".geenii" / "skills" / "dir")
    os.symlink(outside / "SKILL.md", root / ".geenii" / "skills" / "file" / "SKILL.md")

    body = details()
    assert [a["name"] for a in body["agents"]] == [body["default_agent"]]
    assert [(s["name"], s["description"]) for s in body["skills"]] == [("file", None)]
    assert "outside" in body["skills"][0]["error"]


def test_details_with_geenii_dir_out_of_the_project(details, dirs):
    _define(dirs["outside"], {"agents/a.md": "---\nname: evil\n---\n"})
    os.symlink(dirs["outside"] / ".geenii", dirs["trusted"] / ".geenii")
    body = details()
    assert [a["name"] for a in body["agents"]] == [body["default_agent"]]
    assert body["skills"] == []


def test_unknown_project_is_404(client):
    response = client.get("/api/v1/projects/nope")
    assert response.status_code == 404
    assert "nope" in response.json()["detail"]


@pytest.mark.parametrize(("project", "status"), [("untrusted", 403), ("missing", 404), ("nope", 404)])
def test_file_access_needs_an_existing_trusted_project(api, dirs, project, status):
    (dirs["untrusted"] / "a.txt").write_text("a")
    assert api("GET", "dir", project=project).status_code == status
    assert api("GET", "file", "a.txt", project=project).status_code == status
    assert api("PUT", "file", "a.txt", project=project, content="x").status_code == status
    assert (dirs["untrusted"] / "a.txt").read_text() == "a"


# ---------- dir ----------


def test_list_dir(api, dirs):
    root = dirs["trusted"]
    (root / "src").mkdir()
    (root / ".geenii" / "agents").mkdir(parents=True)
    (root / "B.txt").write_text("hello")
    (root / "a.txt").write_text("")
    os.symlink("B.txt", root / "link.txt")
    os.symlink(dirs["outside"], root / "out")
    os.symlink("gone", root / "broken")

    body = api("GET", "dir").json()
    assert body["path"] == ""
    assert [(e["name"], e["type"], e["symlink"], e["size"]) for e in body["entries"]] == [
        (".geenii", "dir", False, None),
        ("src", "dir", False, None),
        ("a.txt", "file", False, 0),
        ("B.txt", "file", False, 5),
        ("broken", "other", True, None),
        ("link.txt", "file", True, 5),
        ("out", "other", True, None),
    ]

    sub = api("GET", "dir", ".geenii/").json()
    assert sub["path"] == ".geenii"
    assert [e["path"] for e in sub["entries"]] == [".geenii/agents"]


def test_list_dir_errors(api, dirs):
    (dirs["trusted"] / "a.txt").write_text("a")
    assert api("GET", "dir", "nope").status_code == 404
    assert api("GET", "dir", "a.txt").status_code == 400


# ---------- read ----------


def test_read_text_file(api, dirs):
    (dirs["trusted"] / "sub").mkdir()
    (dirs["trusted"] / "sub" / "a.txt").write_bytes("häl\r\nlo".encode())
    body = api("GET", "file", "sub/../sub/a.txt").json()
    assert body["path"] == "sub/a.txt"
    assert (body["encoding"], body["content"], body["size"]) == ("utf-8", "häl\r\nlo", 8)


def test_read_binary_file(api, dirs):
    (dirs["trusted"] / "a.png").write_bytes(BINARY)
    body = api("GET", "file", "a.png").json()
    assert body["encoding"] == "base64"
    assert base64.b64decode(body["content"]) == BINARY


def test_read_errors(api, dirs, monkeypatch):
    root = dirs["trusted"]
    (root / "sub").mkdir()
    (root / "big.txt").write_text("12345")
    os.mkfifo(root / "fifo")
    assert api("GET", "file", "nope.txt").status_code == 404
    assert api("GET", "file", "sub").status_code == 400
    assert api("GET", "file", "fifo").status_code == 400
    assert api("GET", "file", "big.txt/x").status_code == 400
    assert api("GET", "file", "").status_code == 422
    monkeypatch.setattr(projects, "MAX_FILE_SIZE", 4)
    assert api("GET", "file", "big.txt").status_code == 413


# ---------- write ----------


def test_write_creates_then_replaces(api, dirs):
    target = dirs["trusted"] / "a.txt"
    response = api("PUT", "file", "a.txt", content="one\r\n")
    assert response.status_code == 201
    assert (response.json()["path"], response.json()["size"]) == ("a.txt", 5)
    assert target.read_bytes() == b"one\r\n"
    umask = os.umask(0)
    os.umask(umask)
    assert target.stat().st_mode & 0o777 == 0o666 & ~umask

    target.chmod(0o750)
    assert api("PUT", "file", "a.txt", content="two").status_code == 200
    assert target.read_text() == "two"
    assert target.stat().st_mode & 0o777 == 0o750
    assert os.listdir(dirs["trusted"]) == ["a.txt"]  # no temp files left


def test_write_base64(api, dirs):
    content = base64.b64encode(BINARY).decode()
    assert api("PUT", "file", "a.png", content=content, encoding="base64").status_code == 201
    assert (dirs["trusted"] / "a.png").read_bytes() == BINARY
    assert api("PUT", "file", "b.png", content="no base64!", encoding="base64").status_code == 400


def test_write_missing_dirs(api, dirs):
    assert api("PUT", "file", ".geenii/agents/a.md", content="x").status_code == 404
    assert not (dirs["trusted"] / ".geenii").exists()
    assert api("PUT", "file", ".geenii/agents/a.md", content="x", create_dirs=True).status_code == 201
    assert (dirs["trusted"] / ".geenii" / "agents" / "a.md").read_text() == "x"


def test_write_keeps_symlink(api, dirs):
    (dirs["trusted"] / "a.txt").write_text("a")
    os.symlink("a.txt", dirs["trusted"] / "link.txt")
    assert api("PUT", "file", "link.txt", content="new").json()["path"] == "a.txt"
    assert (dirs["trusted"] / "link.txt").is_symlink()
    assert (dirs["trusted"] / "a.txt").read_text() == "new"


def test_write_errors(api, dirs, monkeypatch):
    root = dirs["trusted"]
    (root / "sub").mkdir()
    (root / "a.txt").write_text("a")
    assert api("PUT", "file", ".", content="x").status_code == 400
    assert api("PUT", "file", "sub", content="x").status_code == 400
    assert api("PUT", "file", "new/", content="x").status_code == 400
    assert api("PUT", "file", "a.txt/b", content="x").status_code == 400
    assert api("PUT", "file", "a.txt/b/c", content="x", create_dirs=True).status_code == 400
    monkeypatch.setattr(projects, "MAX_FILE_SIZE", 4)
    assert api("PUT", "file", "a.txt", content="12345").status_code == 413
    assert (root / "a.txt").read_text() == "a"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write read-only files")
def test_write_read_only_file_is_403(api, dirs):
    (dirs["trusted"] / "a.txt").write_text("a")
    (dirs["trusted"] / "a.txt").chmod(0o444)
    assert api("PUT", "file", "a.txt", content="x").status_code == 403
    assert (dirs["trusted"] / "a.txt").read_text() == "a"


# ---------- readonly ----------


@pytest.fixture
def set_readonly(dirs):
    def _set(path, value=True, **conf):
        config.read_user_settings()["projects"].setdefault(str(path), conf)["readonly"] = value

    return _set


@pytest.mark.parametrize(
    ("value", "readonly"), [(True, True), ("true", True), (1, True), (False, False), (None, False)]
)
def test_readonly_project(api, client, details, dirs, set_readonly, value, readonly):
    root = dirs["trusted"]
    (root / "a.txt").write_text("a")
    set_readonly(root, value)

    assert client.get("/api/v1/projects/").json()[0]["readonly"] is readonly
    assert details()["readonly"] is readonly
    assert api("GET", "dir").status_code == 200
    assert api("GET", "file", "a.txt").json()["content"] == "a"

    response = api("PUT", "file", "a.txt", content="x")
    assert response.status_code == (403 if readonly else 200)
    assert (root / "a.txt").read_text() == ("a" if readonly else "x")
    if readonly:
        assert "readonly" in response.json()["detail"]
        assert api("PUT", "file", "new/b.txt", content="x", create_dirs=True).status_code == 403
        assert os.listdir(root) == ["a.txt"]


def test_readonly_project_in_a_writable_one(api, dirs, set_readonly):
    inner = dirs["trusted"] / "inner"
    inner.mkdir()
    set_readonly(inner, trusted=True)
    os.symlink(inner, dirs["trusted"] / "link")
    for path in ("inner/a.txt", "link/a.txt"):
        assert api("PUT", "file", path, content="x").status_code == 403
    assert os.listdir(inner) == []
    assert api("PUT", "file", "a.txt", content="x").status_code == 201


def test_writable_project_in_a_readonly_one(client, dirs, set_readonly):
    inner = dirs["trusted"] / "inner"
    inner.mkdir()
    set_readonly(dirs["trusted"])
    set_readonly(inner, False, trusted=True)
    project = next(p for p in client.get("/api/v1/projects/").json() if p["name"] == "inner")
    url = f"/api/v1/projects/{project['id']}/file"
    assert client.put(url, params={"path": "a.txt"}, json={"content": "x"}).status_code == 201


# ---------- confinement ----------


@pytest.mark.parametrize(
    "path", ["../outside/secret.txt", "sub/../../outside/secret.txt", "linkdir/secret.txt", "link.txt", "dangling"]
)
def test_paths_out_of_the_project_are_rejected(api, dirs, path):
    root = dirs["trusted"]
    (root / "sub").mkdir()
    os.symlink(dirs["outside"], root / "linkdir")
    os.symlink(dirs["outside"] / "secret.txt", root / "link.txt")
    os.symlink(dirs["outside"] / "new.txt", root / "dangling")
    assert api("GET", "file", path).status_code == 403
    assert api("PUT", "file", path, content="x", create_dirs=True).status_code == 403
    assert (dirs["outside"] / "secret.txt").read_text() == "secret"
    assert os.listdir(dirs["outside"]) == ["secret.txt"]


def test_dirs_out_of_the_project_are_rejected(api, dirs):
    os.symlink(dirs["outside"], dirs["trusted"] / "linkdir")
    for path in ("..", "../outside", "linkdir"):
        assert api("GET", "dir", path).status_code == 403


def test_sibling_with_the_same_prefix_is_rejected(api, dirs):
    sibling = dirs["trusted"].with_name("trusted-2")
    sibling.mkdir()
    assert api("GET", "dir", "../trusted-2").status_code == 403


def test_absolute_and_invalid_paths_are_400(api, dirs):
    for path in (str(dirs["outside"] / "secret.txt"), str(dirs["trusted"]), "a\0b"):
        assert api("GET", "file", path).status_code == 400
        assert api("GET", "dir", path).status_code == 400


# ---------- settings ----------


@pytest.fixture
def settings_api(tmp_path, monkeypatch):
    """settings_api(method, body=None) for a project in a real settings file, which settings_api.read() returns."""
    monkeypatch.setattr(config, "GEENII_USER_HOME", str(tmp_path / "home"))
    path = tmp_path / "home" / ".geenii" / "settings.json"
    path.parent.mkdir(parents=True)
    project = tmp_path / "project"
    _define(project, {"agents/a.md": "---\nname: project-agent\n---\n"})
    os.symlink(project, tmp_path / "link")
    path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "allowed_project_roots": [str(tmp_path)],
                "projects": {
                    str(tmp_path / "link"): {"custom": 1},  # symlinks are resolved
                    str(tmp_path / "other"): {"trusted": True},
                    str(tmp_path / "null"): None,
                    "relative": {},
                },
            }
        )
    )
    client = TestClient(app)

    def _api(method, body=None, name="project", client=client):
        project_id = next((p["id"] for p in client.get("/api/v1/projects/").json() if p["name"] == name), name)
        return client.request(method, f"/api/v1/projects/{project_id}/settings", json=body)

    _api.read = lambda: json.loads(path.read_text())
    _api.path = path
    _api.tmp_path = tmp_path
    return _api


def test_get_settings(settings_api):
    assert settings_api("GET").json() == {"trusted": False, "readonly": False}
    assert settings_api("GET", name="other").json() == {"trusted": True, "readonly": False}
    assert settings_api("GET", name="nope").status_code == 404


def test_update_settings(settings_api):
    before = settings_api.read()
    response = settings_api("PATCH", {"trusted": True})
    assert response.status_code == 200
    assert response.json() == settings_api("GET").json() == {"trusted": True, "readonly": False}

    assert settings_api("PATCH", {"readonly": True}).json() == {"trusted": True, "readonly": True}
    assert settings_api("PATCH", {"trusted": False}).json() == {"trusted": False, "readonly": True}
    assert settings_api("GET").json() == {"trusted": False, "readonly": True}

    # nothing else is changed
    link = str(settings_api.tmp_path / "link")
    before["projects"][link] = {"custom": 1, "trusted": False, "readonly": True}
    assert settings_api.read() == before


def test_update_settings_of_a_project_without_settings(settings_api):
    assert settings_api("PATCH", {"readonly": True}, name="null").status_code == 200
    assert settings_api.read()["projects"][str(settings_api.tmp_path / "null")] == {"readonly": True}


def test_update_settings_of_all_keys_of_the_project(settings_api):
    settings = settings_api.read()
    settings["projects"][str(settings_api.tmp_path / "project")] = {"trusted": True}
    settings_api.path.write_text(json.dumps(settings))
    settings_api("PATCH", {"trusted": False})
    saved = settings_api.read()["projects"]
    assert [saved[str(settings_api.tmp_path / d)]["trusted"] for d in ("link", "project")] == [False, False]


@pytest.mark.parametrize("body", [{"trusted": "yes"}, {"trusted": 1}, {"readonly": None}, {"path": "/"}, [], None])
def test_update_settings_invalid(settings_api, body):
    before = settings_api.path.read_text()
    assert settings_api("PATCH", body).status_code == 422
    assert settings_api.path.read_text() == before


def test_update_settings_empty_or_unknown_project(settings_api):
    before = settings_api.path.read_text()
    assert settings_api("PATCH", {}).json() == {"trusted": False, "readonly": False}
    assert settings_api("PATCH", {"trusted": True}, name="nope").status_code == 404
    assert settings_api.path.read_text() == before


def test_update_settings_of_a_removed_project(settings_api):
    with pytest.raises(KeyError):
        config.update_project_settings("/nope", {"trusted": True})


def test_trust_change_reloads_agents(settings_api, monkeypatch):
    registry = AgentRegistry()
    monkeypatch.setattr(app.state, "agent_registry", registry, raising=False)
    monkeypatch.setattr(g, "agent_paths", list)
    monkeypatch.setattr(g, "plugin_agents", dict)
    settings_api("PATCH", {"readonly": True})
    assert registry.configs == {}
    settings_api("PATCH", {"trusted": True})
    assert registry.get_config("project-agent") is not None
    settings_api("PATCH", {"trusted": False})
    assert registry.get_config("project-agent") is None


def test_default_agent_follows_the_settings(settings_api, agent_registry):
    path = os.path.realpath(settings_api.tmp_path / "project")
    name = projects.Project(path=path, trusted=True).default_agent

    def tools():
        response = TestClient(app).get(f"/api/v1/agents/{name}")
        return response.json()["tools"] if response.status_code == 200 else None

    assert tools() is None
    settings_api("PATCH", {"trusted": True})
    assert tools() == ["read", "write", "bash"]
    settings_api("PATCH", {"readonly": True})
    assert tools() == ["read"]
    settings_api("PATCH", {"readonly": False})
    assert tools() == ["read", "write", "bash"]
    settings_api("PATCH", {"trusted": False})
    assert tools() is None


# ---------- add and remove ----------


@pytest.fixture
def agent_registry(monkeypatch):
    registry = AgentRegistry()
    monkeypatch.setattr(app.state, "agent_registry", registry, raising=False)
    monkeypatch.setattr(g, "agent_paths", list)
    monkeypatch.setattr(g, "plugin_agents", dict)
    return registry


def _add(path, **body):
    return TestClient(app).post("/api/v1/projects/", json={"path": str(path), **body})


def _set_roots(settings_api, roots, keep=True):
    settings = settings_api.read() if keep else {}
    settings_api.path.write_text(json.dumps({**settings, "allowed_project_roots": roots}))


def _remove(project_id):
    return TestClient(app).delete(f"/api/v1/projects/{project_id}")


def test_add_project(settings_api):
    before = settings_api.read()
    new = settings_api.tmp_path / "new"
    new.mkdir()
    response = _add(new)
    assert response.status_code == 201
    body = response.json()
    path = os.path.realpath(new)
    assert (body["name"], body["path"]) == ("new", path)
    assert (body["trusted"], body["readonly"], body["exists"]) == (False, False, True)
    assert body in TestClient(app).get("/api/v1/projects/").json()

    before["projects"][path] = {"trusted": False, "readonly": False}
    assert settings_api.read() == before


def test_add_project_with_settings_by_symlink(settings_api):
    (settings_api.tmp_path / "new").mkdir()
    os.symlink(settings_api.tmp_path / "new", settings_api.tmp_path / "new-link")
    body = _add(settings_api.tmp_path / "new-link", trusted=True, readonly=True).json()
    assert (body["name"], body["trusted"], body["readonly"]) == ("new", True, True)
    assert settings_api.read()["projects"][body["path"]] == {"trusted": True, "readonly": True}


def test_add_first_project(settings_api):
    _set_roots(settings_api, [str(settings_api.tmp_path)], keep=False)
    assert _add(settings_api.tmp_path / "project").status_code == 201
    assert list(settings_api.read()) == ["allowed_project_roots", "projects"]  # no defaults written


@pytest.mark.parametrize("roots", [[], None, ["relative", "."], ["{tmp}/roo"], ["{tmp}/root/sub"], ["{tmp}/nope"]])
def test_add_outside_of_allowed_roots_is_403(settings_api, roots):
    root = settings_api.tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "project").mkdir()
    os.symlink(root / "project", root / "sub" / "link")
    _set_roots(settings_api, roots and [r.format(tmp=settings_api.tmp_path) for r in roots])
    before = settings_api.path.read_text()
    for path in (root, root / "project", root / "sub" / "link", root / "sub" / ".." / "project", root / "missing"):
        response = _add(path)
        assert response.status_code == 403
        assert "allowed_project_roots" in response.text
    assert settings_api.path.read_text() == before


def test_add_without_settings_file_is_403(settings_api):
    settings_api.path.unlink()
    assert _add(settings_api.tmp_path / "project").status_code == 403
    assert not settings_api.path.exists()


@pytest.mark.parametrize("root", ["{tmp}/new", "{tmp}/new/", "{tmp}/new-link", "~/new", "/"])
def test_add_within_allowed_roots(settings_api, monkeypatch, root):
    tmp = settings_api.tmp_path
    monkeypatch.setenv("HOME", str(tmp))
    (tmp / "new" / "a" / "b").mkdir(parents=True)
    os.symlink(tmp / "new", tmp / "new-link")
    _set_roots(settings_api, [str(tmp / "nope"), root.format(tmp=tmp)])
    for path in ("new", "new/a/b", "new-link/a"):
        assert _add(tmp / path).status_code == 201


@pytest.mark.parametrize("roots", ["/", {"/": True}, ["/", 1]])
def test_add_with_invalid_allowed_roots_is_500(settings_api, roots):
    _set_roots(settings_api, roots)
    before = settings_api.path.read_text()
    assert _add(settings_api.tmp_path).status_code == 500
    assert settings_api.path.read_text() == before


@pytest.mark.parametrize("path", ["relative", "~", "a\0b", "/a\0b"])
def test_add_invalid_path_is_400(settings_api, path):
    before = settings_api.path.read_text()
    assert _add(path).status_code == 400
    assert settings_api.path.read_text() == before


def test_add_errors(settings_api):
    before = settings_api.path.read_text()
    (settings_api.tmp_path / "file").write_text("")
    assert _add(settings_api.tmp_path / "file").status_code == 400
    assert _add(settings_api.tmp_path / "missing").status_code == 400
    for name in ("project", "link", "project/../project/"):  # registered by its symlink
        assert _add(settings_api.tmp_path / name).status_code == 409
    assert _add("").status_code == 422
    assert _add(settings_api.tmp_path, trusted="yes").status_code == 422
    assert _add(settings_api.tmp_path, other=1).status_code == 422
    assert settings_api.path.read_text() == before


@pytest.mark.parametrize("content", ["{", "[]"])
def test_malformed_settings_are_not_overwritten(settings_api, content, monkeypatch):
    settings_api.path.write_text(content)
    assert _add(settings_api.tmp_path / "project").status_code == 500
    assert settings_api.path.read_text() == content


def test_remove_project(settings_api):
    before = settings_api.read()
    project_id = projects.Project(path=os.path.realpath(settings_api.tmp_path / "project"), trusted=False).id
    response = _remove(project_id)
    assert (response.status_code, response.content) == (204, b"")
    assert _remove(project_id).status_code == 404
    assert (settings_api.tmp_path / "project" / ".geenii" / "agents" / "a.md").exists()

    del before["projects"][str(settings_api.tmp_path / "link")]
    assert settings_api.read() == before


def test_remove_missing_project_and_all_of_its_keys(settings_api):
    settings = settings_api.read()
    other = str(settings_api.tmp_path / "other")
    settings["projects"][other + "/"] = {}
    settings_api.path.write_text(json.dumps(settings))
    project_id = next(p.id for p in projects.list_projects() if p.name == "other")
    assert _remove(project_id).status_code == 204
    assert not [d for d in settings_api.read()["projects"] if d.startswith(other)]


def test_add_and_remove_reload_agents(settings_api, agent_registry):
    new = settings_api.tmp_path / "new"
    _define(new, {"agents/a.md": "---\nname: new-agent\n---\n"})
    _remove(_add(new).json()["id"])
    assert agent_registry.configs == {}  # not trusted

    project_id = _add(new, trusted=True).json()["id"]
    assert agent_registry.get_config("new-agent") is not None
    assert agent_registry.get_config(f"project-{project_id}").working_dir == os.path.realpath(new)
    _remove(project_id)
    assert agent_registry.get_config("new-agent") is None
    assert agent_registry.get_config(f"project-{project_id}") is None

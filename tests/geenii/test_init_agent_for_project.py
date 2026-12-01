import json
import os
import sys
import threading

import pytest
from fastapi.testclient import TestClient

from geenii import config, g, project_mcp, projects
from geenii.agent.registry import AgentRegistry, AgentSpec
from geenii.server.chat_sessions import ChatSessionStore
from geenii.server.server import app
from geenii.tool.common import ToolCallContext

SERVER = """
import os
from fastmcp import FastMCP

mcp = FastMCP("test")

@mcp.tool
def info() -> dict:
    return {"cwd": os.getcwd(), "pid": os.getpid(), "value": os.environ.get("VALUE")}

mcp.run(show_banner=False)
"""


def _skill(project, directory, name=None, body="do it"):
    path = project / ".geenii" / "skills" / directory
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(f"---\nname: {name or directory}\ndescription: of {project.name}\n---\n{body}\n")


def _mcp(project, servers, env=None):
    path = project / ".geenii" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers, "env": env or {}}))


@pytest.fixture
def env(mcp_dirs, tmp_path, monkeypatch):
    """Two trusted projects ("one", "two"), an untrusted one, and a user with a global skill."""
    settings = {"projects": {}}
    for name in ("one", "two", "untrusted"):
        (tmp_path / name / ".geenii").mkdir(parents=True)
        settings["projects"][str(tmp_path / name)] = {"trusted": name != "untrusted"}
    monkeypatch.setattr(config, "read_user_settings", lambda: settings)
    monkeypatch.setattr(g, "agent_paths", list)
    monkeypatch.setattr(g, "plugin_agents", dict)
    _skill(tmp_path / "home", "global-skill")
    _skill(tmp_path / "home", "shared")
    yield tmp_path
    project_mcp.shutdown()


@pytest.fixture
def discovered(monkeypatch):
    """Fake discovery: each server has the tool "t". Returns the (name, config) of the discoveries."""
    calls = []

    def discover(key):
        calls.append(project_mcp._configs[key])
        if calls[-1][0] == "broken":
            raise RuntimeError("down")
        return [{"name": "t", "description": None}]

    monkeypatch.setattr(project_mcp, "_discover", discover)
    return calls


def _project(env, name="one", **kwargs):
    project = next(p for p in projects.list_projects() if p.name == name)
    return projects.Project(**{"path": project.path, "trusted": project.trusted, **kwargs})


def _default(project):
    return g.init_agent_for_project(project, projects.default_agent_spec(project))


# ---------- which project ----------


def test_agent_project(env):
    one, two = _project(env), _project(env, "two")

    def find(**kwargs):
        project = projects.get_agent_project(AgentSpec(**{"name": "a", "scope": "project", **kwargs}))
        return project and project.path

    assert find(working_dir=one.path) == one.path
    assert find(working_dir=two.path + "/") == two.path
    assert find(working_dir=one.path, scope="user") is None
    assert find(working_dir=one.path + "/sub") is None
    assert find(working_dir=str(env / "untrusted")) is None
    assert find() is None
    # also if an agent file replaces the default agent
    assert find(name=two.default_agent, scope="user") == two.path


def test_untrusted_project(env, discovered):
    project = _project(env, "untrusted")
    with pytest.raises(ValueError, match="not trusted"):
        g.init_agent_for_project(project, AgentSpec(name="a", scope="project", working_dir=project.path))
    with pytest.raises(ValueError, match="not trusted"):
        project_mcp.register_tools(g.ToolRegistry(), project, [])


# ---------- skills ----------


def test_skills_of_the_default_agent(env):
    _skill(env / "one", "b")
    _skill(env / "one", "dir", name="a")
    (env / "one" / ".geenii" / "skills" / "broken").mkdir()
    (env / "one" / ".geenii" / "skills" / "broken" / "SKILL.md").write_text("nothing")
    _skill(env / "two", "other")
    project = _project(env)
    spec = projects.default_agent_spec(project)
    assert spec.skills == ["a", "b"]
    _skill(env / "one", "new")  # after the registry was built
    agent = g.init_agent_for_project(project, spec)
    assert agent.skills.names() == {"a", "b", "new"}


def test_skills_of_a_defined_agent(env):
    _skill(env / "one", "shared")
    _skill(env / "one", "unlisted")
    _skill(env / "one", "dir", name="by-name")
    _skill(env / "two", "other")
    project = _project(env)
    agent = g.init_agent_for_project(
        project,
        AgentSpec(
            name="a",
            scope="project",
            working_dir=project.path,
            file_path=None,
            skills=["shared", "global-skill", "by-name", "other"],
        ),
    )
    assert agent.skills.names() == {"shared", "global-skill", "by-name"}
    assert agent.skills.get("shared").description == "of one"  # the project's wins
    # like other skills, they can be activated without being listed
    assert agent.skills.load("unlisted").description == "of one"
    assert agent.skills.load("other") is None


def test_skill_symlink_out_of_the_project_is_not_loaded(env):
    _skill(env / "outside", "evil")
    (env / "one" / ".geenii" / "skills").mkdir()
    os.symlink(env / "outside" / ".geenii" / "skills" / "evil", env / "one" / ".geenii" / "skills" / "evil")
    assert _default(_project(env)).skills.names() == set()


# ---------- MCP servers ----------


def test_mcp_servers_of_the_default_agent(env, discovered):
    _mcp(env / "one", {"a": {"command": "x"}, "b": {"url": "http://localhost/mcp"}, "broken": {"command": "y"}})
    _mcp(env / "two", {"a": {"command": "z"}})
    agent = _default(_project(env))
    tools = {"mcp__a__t", "mcp__b__t"}
    assert tools <= agent.tools.list_tool_names()
    assert agent.allowed_tools == {"read", "write", "bash", *tools}
    assert set(agent.mcp_servers) == {"a", "b", "broken"}
    assert sorted(name for name, _ in discovered) == ["a", "b", "broken"]


def test_readonly_default_agent_has_no_mcp_servers(env, discovered):
    _mcp(env / "one", {"a": {"command": "x"}})
    agent = _default(_project(env, readonly=True))
    assert (agent.allowed_tools, discovered) == ({"read"}, [])


def test_mcp_servers_of_a_defined_agent(env, discovered, monkeypatch):
    _mcp(env / "one", {"a": {"command": "x"}, "unlisted": {"command": "x"}})
    _mcp(env / "two", {"other": {"command": "x"}})
    loaded = []
    monkeypatch.setattr(g, "init_mcp_server_tools", lambda registry, names, timeout: loaded.append(names))
    project = _project(env)
    agent = g.init_agent_for_project(
        project,
        AgentSpec(
            name="a", scope="project", working_dir=project.path, mcp_servers=["a", "global", "other"], tools=["mcp__a__t"]
        ),
    )
    assert [name for name, _ in discovered] == ["a"]
    assert loaded == [{"global", "other"}]  # not the global server "a"
    assert agent.tools.list_tool_names() == {"mcp__a__t"}
    assert agent.allowed_tools == {"mcp__a__t"}


def test_discovery_is_shared_until_the_config_changes(env, discovered):
    _mcp(env / "one", {"a": {"command": "x"}})
    _mcp(env / "two", {"a": {"command": "x"}})  # the same name and command, but another project
    for _ in range(2):
        _default(_project(env))
        _default(_project(env, "two"))
    assert len(discovered) == 2
    _mcp(env / "one", {"a": {"command": "changed"}})
    _default(_project(env))
    assert len(discovered) == 3


def test_slow_servers_are_skipped(env, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(project_mcp, "_discover", lambda key: release.wait(5) and [])
    monkeypatch.setattr(g, "MCP_AGENT_WAIT_TIMEOUT", 0.05)
    _mcp(env / "one", {"a": {"command": "x"}})
    try:
        assert _default(_project(env)).allowed_tools == {"read", "write", "bash"}
    finally:
        release.set()


def test_server_configs(env):
    (env / "home" / ".geenii" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"user": {"command": "u"}}, "env": {"A": "user-a", "B": "user-b"}})
    )
    _mcp(
        env / "one",
        {
            "stdio": {"command": "x", "args": ["${A}", "${B}", "${C}"]},
            "sub": {"command": "x", "cwd": "sub", "keep_alive": True},
            "abs": {"command": "x", "cwd": "/tmp"},
            "http": {"url": "http://localhost/mcp", "headers": {"X": "${B}"}},
            "invalid": {"args": []},
            "bad name": {"command": "x"},
        },
        env={"A": "project-a"},
    )
    path = _project(env).path
    assert projects.mcp_server_configs(_project(env)) == {
        "stdio": {"command": "x", "args": ["project-a", "user-b", "${C}"], "cwd": path, "keep_alive": False},
        "sub": {"command": "x", "cwd": f"{path}/sub", "keep_alive": True},
        "abs": {"command": "x", "cwd": "/tmp", "keep_alive": False},
        "http": {"url": "http://localhost/mcp", "headers": {"X": "user-b"}},
    }


@pytest.mark.parametrize("content", ["{", "[]", '{"mcpServers": []}', '{"env": 1}', "{}"])
def test_server_configs_of_an_invalid_file(env, content):
    (env / "one" / ".geenii" / "mcp.json").write_text(content)
    assert projects.mcp_server_configs(_project(env)) == {}
    assert _default(_project(env)).allowed_tools == {"read", "write", "bash"}


def test_real_server(env, monkeypatch):
    """Discovery and tool calls of a stdio server, until the project is no longer trusted."""
    (env / "one" / "server.py").write_text(SERVER)
    conf = {"command": sys.executable, "args": ["server.py"], "env": {"VALUE": "${V}"}}
    _mcp(env / "one", {"srv": conf}, env={"V": "1"})
    project = _project(env)
    tool = _default(project).tools.get("mcp__srv__info")

    def call():
        return tool.invoke({}, ctx=ToolCallContext(cwd="/"))

    first = call().structured_content
    assert (first["cwd"], first["value"]) == (project.path, "1")
    assert call().structured_content["pid"] == first["pid"]  # the connection is kept

    _mcp(env / "one", {"srv": conf}, env={"V": "2"})
    second = call().structured_content
    assert second["value"] == "2"
    with pytest.raises(ProcessLookupError):
        os.kill(first["pid"], 0)

    config.read_user_settings()["projects"][str(env / "one")] = {"trusted": False}
    project_mcp.close_untrusted_clients()
    with pytest.raises(ProcessLookupError):
        os.kill(second["pid"], 0)
    result = call()
    assert result.is_error and "not trusted" in result.text
    assert project_mcp._clients == {}


# ---------- server ----------


def test_chat_sessions_use_the_project(env, discovered):
    _skill(env / "one", "s")
    _mcp(env / "one", {"a": {"command": "x"}})
    registry = g.init_global_agent_registry(projects=True)
    store = ChatSessionStore(env / "chats", registry)
    session = store.create(_project(env).default_agent)
    agent = store.runner(session.id).agent
    assert agent.skills.names() == {"s"}
    assert "mcp__a__t" in agent.allowed_tools


def test_commands_list_the_skills_of_the_project(env, monkeypatch):
    monkeypatch.setattr(app.state, "agent_registry", g.init_global_agent_registry(projects=True), raising=False)
    _skill(env / "one", "late")
    response = TestClient(app).get(f"/api/v1/agents/{_project(env).default_agent}/commands")
    assert {"command": "late", "description": "of one"}.items() <= next(
        c for c in response.json() if c["command"] == "late"
    ).items()


def test_saved_project_agents_have_a_working_dir(env, monkeypatch):
    agents = env / "one" / ".geenii" / "agents"
    registry = AgentRegistry()
    monkeypatch.setattr(app.state, "agent_registry", registry, raising=False)
    monkeypatch.setattr("geenii.server.agents_routes.agent_paths", lambda: [(str(agents), "project")])
    spec = {"name": "new", "model": "fake:test"}
    response = TestClient(app).post("/api/v1/agents/", json={"spec": spec, "scope": "project"})
    assert response.json()["working_dir"] == _project(env).path
    assert projects.get_agent_project(registry.get_config("new")).name == "one"

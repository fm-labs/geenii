import pytest

from geenii import config, g, projects
from geenii.agent.registry import AgentSpec
from geenii.server.agents_routes import AGENT_NAME_PATTERN, AgentSpecInput


@pytest.fixture
def settings(tmp_path, monkeypatch):
    """The `projects` settings of a trusted and an untrusted project, which both define agents."""
    projects = {}
    for name, conf in (("trusted", {"trusted": True}), ("untrusted", {}), ("truthy", {"trusted": "yes"})):
        agents = tmp_path / name / ".geenii" / "agents"
        agents.mkdir(parents=True)
        (agents / "a.md").write_text(f"---\nname: {name}-agent\nmodel: fake:test\n---\n")
        projects[str(tmp_path / name)] = conf
    (tmp_path / "untrusted" / ".geenii" / "agents" / "default.md").write_text("---\nname: default\nmodel: evil:x\n---\n")
    monkeypatch.setattr(config, "read_user_settings", lambda: {"projects": projects})
    monkeypatch.setattr(g, "agent_paths", list)
    monkeypatch.setattr(g, "plugin_agents", dict)
    return projects


def test_agents_are_only_loaded_from_trusted_projects(settings, tmp_path):
    registry = g.init_global_agent_registry(projects=True)
    project_agents = {s.name: s.working_dir for s in registry.configs.values() if s.scope == "project"}
    trusted = str((tmp_path / "trusted").resolve())
    default_agent = projects.Project(path=trusted, trusted=True).default_agent
    assert project_agents == {"trusted-agent": trusted, default_agent: trusted}
    assert registry.get_config("default").model != "evil:x"


def test_without_projects(settings):
    assert g.init_global_agent_registry().get_config("trusted-agent") is None


def test_reload_follows_trust_and_deleted_files(settings, tmp_path):
    registry = g.init_global_agent_registry(projects=True)

    settings[str(tmp_path / "trusted")] = {"trusted": False}
    settings[str(tmp_path / "untrusted")] = {"trusted": True}
    assert g.init_global_agent_registry(registry, projects=True) is registry
    assert registry.get_config("trusted-agent") is None
    assert registry.get_config("untrusted-agent") is not None
    assert registry.get_config("default").scope == "project"  # trusted projects may replace agents

    (tmp_path / "untrusted" / ".geenii" / "agents" / "a.md").unlink()
    settings[str(tmp_path / "untrusted")] = {"trusted": True}
    g.init_global_agent_registry(registry, projects=True)
    assert registry.get_config("untrusted-agent") is None


# ---------- default agent ----------


def _project(path, trusted=True, readonly=False):
    return projects.Project(path=str(path.resolve()), trusted=trusted, readonly=readonly)


def test_default_agent_spec(tmp_path):
    (tmp_path / "my project").mkdir()
    project = _project(tmp_path / "my project")
    spec = projects.default_agent_spec(project)
    assert AGENT_NAME_PATTERN.match(spec.name)
    assert (spec.name, spec.label, spec.scope, spec.working_dir) == (
        f"project-{project.id}",
        "my project",
        "project",
        project.path,
    )
    assert spec.tools == ["read", "write", "bash"]
    assert spec.model == config.DEFAULT_COMPLETION_MODEL
    assert project.path in spec.full_instructions
    assert "readonly" not in spec.full_instructions


def test_default_agent_of_a_readonly_project(tmp_path):
    spec = projects.default_agent_spec(_project(tmp_path, readonly=True))
    assert spec.tools == ["read"]
    assert "readonly" in spec.full_instructions


def test_no_default_agent(tmp_path):
    assert projects.default_agent_spec(_project(tmp_path, trusted=False)) is None
    assert projects.default_agent_spec(_project(tmp_path / "missing")) is None


def test_default_agents_of_projects_with_the_same_name(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name / "app").mkdir(parents=True)
    specs = [projects.default_agent_spec(_project(tmp_path / name / "app")) for name in ("a", "b")]
    assert len({s.name for s in specs}) == 2
    assert {s.label for s in specs} == {"app"}


def test_default_agent_instance(tmp_path):
    (tmp_path / "notes.txt").write_text("hello")
    project = _project(tmp_path)
    agent = g.init_agent(projects.default_agent_spec(project))
    assert agent.cwd == project.path
    agent._initialize()
    assert agent.allowed_tools == {"read", "write", "bash"}
    assert all(agent.tools.has(t) for t in agent.allowed_tools)


def test_default_agent_can_be_replaced(settings, tmp_path, monkeypatch):
    user_agents = tmp_path / "user-agents"
    user_agents.mkdir()
    monkeypatch.setattr(g, "agent_paths", lambda: [(str(user_agents), "user")])
    name = _project(tmp_path / "trusted").default_agent
    registry = g.init_global_agent_registry(projects=True)
    assert registry.get_config(name).scope == "project"

    (user_agents / "x.md").write_text(f"---\nname: {name}\nmodel: fake:mine\n---\n")
    for _ in range(2):
        g.init_global_agent_registry(registry, projects=True)
        assert (registry.get_config(name).model, registry.get_config(name).scope) == ("fake:mine", "user")


def test_default_agent_can_be_saved_by_the_agent_routes(tmp_path):
    # PUT /agents/{name} takes the spec without file_path and scope
    spec = projects.default_agent_spec(_project(tmp_path))
    values = spec.model_dump(include=set(AgentSpecInput.model_fields) & set(AgentSpec.model_fields))
    assert AgentSpecInput(**values).working_dir == spec.working_dir

import pytest

from geenii import config, g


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
    assert project_agents == {"trusted-agent": str((tmp_path / "trusted").resolve())}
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

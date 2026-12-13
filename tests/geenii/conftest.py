import pytest

from geenii import ai, config, mcp_config, proc_events
from geenii.pm import process_manager as pm_mod


@pytest.fixture(autouse=True)
def isolated_ai_logs(tmp_path, monkeypatch):
    """Keep the completion and usage logs of test calls out of the real cache dir."""
    path = tmp_path / "ai-cache"
    monkeypatch.setattr(ai, "GEENII_CACHE_DIR", str(path))
    return path


@pytest.fixture(autouse=True)
def isolated_proc_events(tmp_path, monkeypatch):
    """Keep the process event log of test runs out of the real cache dir. Returns the log dir."""
    path = tmp_path / "proc-cache"
    monkeypatch.setattr(proc_events, "GEENII_CACHE_DIR", str(path))
    return path / "logs"


@pytest.fixture(autouse=True)
def isolated_processes_dir(tmp_path, monkeypatch):
    """Keep process records of default-constructed ProcessManagers out of the real cache dir."""
    path = tmp_path / "default-processes"
    monkeypatch.setattr(pm_mod, "PROCESSES_DIR", str(path))
    return path


@pytest.fixture(autouse=True)
def isolated_flow_runs(tmp_path, monkeypatch):
    """Keep flow runs (e.g. of the daemon's flow runner) and its trigger scan out of the real ~/.geenii."""
    from geenii.flow import daemon as flow_daemon
    from geenii.flow import store as flow_store

    root = tmp_path / "flow-runs"
    monkeypatch.setattr(flow_store, "default_store_root", lambda: root)
    monkeypatch.setattr(flow_daemon, "default_store_root", lambda: root)
    monkeypatch.setattr(flow_daemon, "user_flow_dir", lambda: str(tmp_path / "user-flows"))
    return root


@pytest.fixture
def mcp_dirs(tmp_path, monkeypatch):
    """Point the root (user home) and project mcp.json at temp dirs, with empty caches. Returns both paths."""
    home = tmp_path / "home"
    project = tmp_path / "project"
    monkeypatch.setattr(config, "GEENII_USER_HOME", str(home))
    monkeypatch.setattr(config, "GEENII_WORKING_DIR", str(project))
    monkeypatch.setattr(mcp_config, "config", None)
    monkeypatch.setattr(mcp_config, "_client_cache", {})
    return home / ".geenii" / "mcp.json", project / ".geenii" / "mcp.json"

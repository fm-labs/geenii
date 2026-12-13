import pytest

from geenii import config


@pytest.fixture(autouse=True)
def isolated_geenii_home(tmp_path, monkeypatch):
    """Keep run stores, flows and shared services of tests out of the real home and working dir"""
    home = tmp_path / "home"
    work = tmp_path / "work"
    monkeypatch.setenv("GEENII_HOME", str(home / ".geenii"))
    monkeypatch.setattr(config, "GEENII_USER_HOME", str(home))
    monkeypatch.setattr(config, "GEENII_WORKING_DIR", str(work))
    return home

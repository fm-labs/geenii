import json

import pytest
from fastapi.testclient import TestClient

from geenii import config
from geenii.server.server import app

URL = "/api/v1/settings/integrations"


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"theme": "dark", "userSettings": {"ui": {"x": 1}}}))
    monkeypatch.setattr(config, "user_settings_path", lambda: str(path))
    return path


@pytest.fixture
def client(settings_path):
    return TestClient(app)


BODY = {
    "providers": {
        "ollama": {
            "enabled": True,
            "config": {"base_url": "http://localhost:11434"},
            "updated_at": "2026-12-08T10:12:03.511Z",
        },
        "anthropic": {
            "enabled": True,
            "config": {"api_key": "sk-ant-test", "base_url": "https://api.anthropic.com"},
            "updated_at": "2026-12-08T10:13:47.090Z",
        },
    },
    "setup_completed_at": "2026-12-08T10:14:02.334Z",
}


def test_get_empty(client):
    assert client.get(URL).json() == {"providers": {}}


def test_put_stores_at_root(client, settings_path):
    res = client.put(URL, json=BODY)
    assert res.status_code == 200
    assert res.json() == BODY
    saved = json.loads(settings_path.read_text())
    assert saved["providers"] == BODY["providers"]
    assert saved["setup_completed_at"] == BODY["setup_completed_at"]
    # other settings are kept
    assert saved["theme"] == "dark"
    assert saved["userSettings"] == {"ui": {"x": 1}}
    assert client.get(URL).json() == BODY


def test_put_replaces_providers(client, settings_path):
    client.put(URL, json=BODY)
    body = {"providers": {"ollama": BODY["providers"]["ollama"]}}
    assert client.put(URL, json=body).json() == body
    saved = json.loads(settings_path.read_text())
    assert list(saved["providers"]) == ["ollama"]
    assert "setup_completed_at" not in saved


def test_put_invalid(client):
    assert client.put(URL, json={"providers": {"x": {"config": "nope"}}}).status_code == 422


def test_get_skips_invalid_entries(client, settings_path):
    settings_path.write_text(json.dumps({"providers": {"ok": {"enabled": False}, "bad": "x"}, "setup_completed_at": 1}))
    assert client.get(URL).json() == {"providers": {"ok": {"enabled": False, "config": {}}}}


def test_get_provider_config(client, settings_path):
    client.put(URL, json=BODY)
    assert config.get_provider_config("ollama") == {"base_url": "http://localhost:11434"}
    assert config.get_provider_config("geenii-provider-anthropic")["api_key"] == "sk-ant-test"
    assert config.get_provider_config("openai") is None
    client.put(URL, json={"providers": {"ollama": {"enabled": False, "config": {"base_url": "x"}}}})
    assert config.get_provider_config("ollama") is None

from typing import Annotated, Any

from fastapi import APIRouter, Body, HTTPException, Path
from pydantic import BaseModel, Field

from geenii import config

router = APIRouter(prefix="/settings", tags=["settings"])

# Key of the UI user settings in settings.json: {"userSettings": {"<namespace>": {...}}}
USER_SETTINGS_KEY = "userSettings"

Namespace = Annotated[str, Path(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]


def _user_settings(settings: dict) -> dict:
    section = settings.get(USER_SETTINGS_KEY)
    return section if isinstance(section, dict) else {}


@router.get("/user")
def get_user_settings() -> dict[str, dict]:
    """All namespaces of the user settings (namespaces that aren't objects are left out)."""
    section = _user_settings(config.read_user_settings())
    return {ns: values for ns, values in section.items() if isinstance(values, dict)}


@router.get("/user/{namespace}")
def get_user_settings_namespace(namespace: Namespace) -> dict[str, Any]:
    """The user settings of NAMESPACE; empty if none are saved yet."""
    values = _user_settings(config.read_user_settings()).get(namespace)
    return values if isinstance(values, dict) else {}


@router.put("/user/{namespace}")
def put_user_settings_namespace(namespace: Namespace, values: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """Replace the user settings of NAMESPACE with VALUES; returns the saved values."""

    def update(settings: dict) -> None:
        section = settings.get(USER_SETTINGS_KEY)
        if not isinstance(section, dict):
            section = settings[USER_SETTINGS_KEY] = {}
        section[namespace] = values

    try:
        config.update_user_settings(update)
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"Can't update the user settings: {e}")
    return values


# Integrations (AI providers, ...) set up in the UI. Stored at the root of settings.json:
# {"providers": {"<provider key>": {...}}, "setup_completed_at": "<ISO timestamp>"}
# TODO: keep secrets in the config (api keys, ...) in a secure config storage
PROVIDERS_KEY = "providers"
SETUP_COMPLETED_AT_KEY = "setup_completed_at"


class IntegrationConfig(BaseModel):
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)  # form data, shaped by the catalog item's input_schema
    updated_at: str | None = None  # ISO timestamp


class IntegrationsSettings(BaseModel):
    providers: dict[str, IntegrationConfig] = Field(default_factory=dict)  # keyed by provider key, e.g. "ollama"
    setup_completed_at: str | None = None  # ISO timestamp, set when the setup is finished


def _integrations_settings(settings: dict) -> IntegrationsSettings:
    providers = settings.get(PROVIDERS_KEY)
    completed = settings.get(SETUP_COMPLETED_AT_KEY)
    return IntegrationsSettings(
        # entries that aren't valid integration configs are left out
        providers={
            name: IntegrationConfig.model_validate(conf)
            for name, conf in (providers.items() if isinstance(providers, dict) else [])
            if isinstance(conf, dict) and isinstance(conf.get("config", {}), dict)
        },
        setup_completed_at=completed if isinstance(completed, str) else None,
    )


@router.get("/integrations", response_model_exclude_none=True)
def get_integrations_settings() -> IntegrationsSettings:
    """The integrations settings; empty if none are saved yet."""
    return _integrations_settings(config.read_user_settings())


@router.put("/integrations", response_model_exclude_none=True)
def put_integrations_settings(values: IntegrationsSettings) -> IntegrationsSettings:
    """Replace the integrations settings with VALUES (all providers at once); returns the saved values."""

    def update(settings: dict) -> None:
        settings[PROVIDERS_KEY] = {name: conf.model_dump(exclude_none=True) for name, conf in values.providers.items()}
        if values.setup_completed_at is None:
            settings.pop(SETUP_COMPLETED_AT_KEY, None)
        else:
            settings[SETUP_COMPLETED_AT_KEY] = values.setup_completed_at

    try:
        saved = config.update_user_settings(update)
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"Can't update the integrations settings: {e}")
    return _integrations_settings(saved)

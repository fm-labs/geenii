"""
Env and secrets of a flow run, and the redaction of secret values.

Secrets are resolved through a SecretProvider, chosen by the `from:` key of the
secret's declaration. Only the env provider exists for now; encrypted-file and
Vault providers can be added later without changing flow files beyond `from:`.
"""

import abc
import threading
from collections.abc import Mapping
from typing import Any, Literal

import pydantic

MASK = "***"
# secret values shorter than this aren't masked: replacing them would mangle unrelated text
MIN_REDACT_LENGTH = 4


class SecretSpec(pydantic.BaseModel):
    """Declaration of a secret in a flow or service file. `{}` (or null) reads the env var of the same name."""

    model_config = pydantic.ConfigDict(extra="forbid", populate_by_name=True)

    from_: Literal["env"] = pydantic.Field("env", alias="from", description="Where the secret is read from")
    name: str | None = pydantic.Field(None, description="Name in the provider (default: the secret's name)")


def _none_as_empty(v: Any) -> Any:
    return {} if v is None else v


SecretDecls = dict[str, SecretSpec]


class SecretProvider(abc.ABC):
    @abc.abstractmethod
    def get(self, name: str, spec: SecretSpec, env: Mapping[str, str]) -> str | None:
        """The secret's value, or None if it isn't set. env is the run's process env."""


class EnvSecretProvider(SecretProvider):
    """Reads secrets from the run's process env (the daemon's or CLI's env plus the run's env overrides)"""

    def get(self, name: str, spec: SecretSpec, env: Mapping[str, str]) -> str | None:
        return env.get(spec.name or name)


_PROVIDERS: dict[str, SecretProvider] = {"env": EnvSecretProvider()}


def get_secret_provider(kind: str) -> SecretProvider:
    try:
        return _PROVIDERS[kind]
    except KeyError:
        raise ValueError(f"Unknown secret provider '{kind}'") from None


def register_secret_provider(kind: str, provider: SecretProvider):
    _PROVIDERS[kind] = provider


def parse_secret_decls(value: Any) -> SecretDecls:
    """Validate a `secrets:` mapping; null values mean the default declaration"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("secrets must be a mapping of name -> declaration")
    return {k: SecretSpec.model_validate(_none_as_empty(v)) for k, v in value.items()}


def parse_env_decls(value: Any) -> dict[str, str | None]:
    """Validate an `env:` mapping of name -> default (null: no default). Scalars are turned into strings."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("env must be a mapping of name -> default value")
    result: dict[str, str | None] = {}
    for k, v in value.items():
        if v is None or isinstance(v, str):
            result[str(k)] = v
        elif isinstance(v, bool):
            result[str(k)] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            result[str(k)] = str(v)
        else:
            raise ValueError(f"env '{k}': the default must be a string, number, boolean or null")
    return result


class Redactor:
    """Masks known secret values in strings, dicts and lists (thread-safe)."""

    def __init__(self):
        self._values: set[str] = set()
        self._lock = threading.Lock()

    def add(self, value: Any):
        if isinstance(value, str) and len(value) >= MIN_REDACT_LENGTH:
            with self._lock:
                self._values.add(value)

    def __bool__(self) -> bool:
        return bool(self._values)

    def redact(self, value: Any) -> Any:
        if not self._values:
            return value
        with self._lock:
            # longest first, so a secret containing another one is masked as a whole
            values = sorted(self._values, key=len, reverse=True)
        return _redact(value, values)


def _redact(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        for s in secrets:
            if s in value:
                value = value.replace(s, MASK)
        return value
    if isinstance(value, dict):
        return {k: _redact(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v, secrets) for v in value]
    if isinstance(value, pydantic.BaseModel):
        return _redact(value.model_dump(), secrets)
    return value

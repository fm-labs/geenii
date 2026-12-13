"""
Flow services: shared, configured objects (API clients, connections) that steps use.

A flow declares service instances under `services:` (id -> type + config), or
refers to shared definitions in ~/.geenii/services/<id>.yaml and
./.geenii/services/<id>.yaml (the project's override the user's). Services are
opened lazily on first use and closed when the run ends (or suspends).
"""

import contextvars
import importlib
import inspect
import json
import logging
import threading
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

import pydantic
import yaml

from geenii.flow.errors import FlowError
from geenii.flow.secrets import SecretDecls, parse_env_decls, parse_secret_decls

if TYPE_CHECKING:
    from geenii.flow.flow import FlowContext

logger = logging.getLogger(__name__)

SERVICE_FILE_SUFFIXES = (".yaml", ".yml", ".json", ".toml")


class ServiceSpec(pydantic.BaseModel):
    """A service instance: its type and config, plus the env and secret names its config uses"""

    model_config = pydantic.ConfigDict(extra="forbid")

    type: str | None = None
    description: str | None = None
    config: dict[str, Any] = {}
    env: dict[str, str | None] = {}
    secrets: SecretDecls = {}

    @pydantic.field_validator("env", mode="before")
    @classmethod
    def _env(cls, v: Any) -> Any:
        return parse_env_decls(v)

    @pydantic.field_validator("secrets", mode="before")
    @classmethod
    def _secrets(cls, v: Any) -> Any:
        return parse_secret_decls(v)

    @pydantic.field_validator("config", mode="before")
    @classmethod
    def _config(cls, v: Any) -> Any:
        return {} if v is None else v

    def merged_over(self, base: "ServiceSpec") -> "ServiceSpec":
        """This (a flow's) spec over a shared definition: config keys, env and secrets are merged"""
        return ServiceSpec(
            type=self.type or base.type,
            description=self.description or base.description,
            config={**base.config, **self.config},
            env={**base.env, **self.env},
            secrets={**base.secrets, **self.secrets},
        )


# the step calling a service method (set by the service_call processor), for FlowService.stopping
current_step: contextvars.ContextVar[Any] = contextvars.ContextVar("flow_service_current_step", default=None)


def service_method(fn: Callable) -> Callable:
    """Marks a service method as callable from flows (the `service_call` processor)"""
    fn.__flow_service_method__ = True
    return fn


class FlowService:
    """
    Base class for services. Subclasses set config_model and implement open/close/values,
    and expose callable methods with @service_method.
    """

    type_name: ClassVar[str | None] = None
    config_model: ClassVar[type[pydantic.BaseModel] | None] = None
    title: ClassVar[str | None] = None
    category: ClassVar[str | None] = None
    icon: ClassVar[str | None] = None
    # False: the engine never runs two steps using this service at the same time
    thread_safe: ClassVar[bool] = True

    def __init__(self, config: dict | None, ctx: "FlowContext | None" = None, service_id: str | None = None):
        config = config or {}
        self.config = self.config_model.model_validate(config) if self.config_model else config
        self.ctx = ctx
        self.id = service_id or self.type_name

    def open(self) -> None:
        """Connect / authenticate. Called once, on first use."""

    def close(self) -> None:
        """Release resources. Called once when the run ends, fails or suspends."""

    def values(self) -> dict:
        """Values readable as ${services.<id>.<key>} (no secrets)"""
        return {}

    def describe(self) -> dict:
        return {"id": self.id, "type": self.type_name, "values": self.values(), "methods": sorted(self.methods())}

    @classmethod
    def methods(cls) -> dict[str, Callable]:
        """The allow-listed (@service_method) methods by name"""
        return {
            name: fn
            for name, fn in inspect.getmembers(cls, predicate=inspect.isfunction)
            if getattr(fn, "__flow_service_method__", False)
        }

    def call(self, method: str, args: dict | None = None, stream: bool = False) -> Any:
        """
        Call an allow-listed method. A method may be a generator that yields StepEvents (e.g. output
        lines) and returns its result: with stream=True the generator is returned, else it is run
        to the end and its result returned.
        """
        if method not in self.methods():
            raise FlowError(f"Service '{self.id}' ({self.type_name}) has no callable method '{method}'")
        result = getattr(self, method)(**(args or {}))
        if inspect.isgenerator(result) and not stream:
            try:
                while True:
                    next(result)
            except StopIteration as done:
                return done.value
        return result

    @property
    def stopping(self) -> bool:
        """True once the calling step was cancelled (or timed out) or the run is stopping"""
        step = current_step.get()
        if step is not None:
            return bool(step.stopping)
        return bool(self.ctx is not None and getattr(self.ctx, "stopping", False))

    @classmethod
    def describe_type(cls) -> dict:
        doc = inspect.cleandoc(cls.__doc__ or "")
        methods = {}
        for name, fn in cls.methods().items():
            mdoc = inspect.cleandoc(fn.__doc__ or "")
            params = [p for p in inspect.signature(fn).parameters if p != "self"]
            methods[name] = {"description": mdoc, "parameters": params}
        return {
            "name": cls.type_name,
            "title": cls.title or (cls.type_name or cls.__name__).replace("_", " ").title(),
            "description": doc,
            "category": cls.category,
            "icon": cls.icon,
            "thread_safe": cls.thread_safe,
            "config_schema": cls.config_model.model_json_schema() if cls.config_model else None,
            "methods": methods,
        }


_SERVICE_REGISTRY: dict[str, type[FlowService]] = {}

S = TypeVar("S", bound=FlowService)


def register_service(name: str):
    """Class decorator registering a service type under a short name"""

    def decorator(cls: type[FlowService]) -> type[FlowService]:
        cls.type_name = name
        _SERVICE_REGISTRY[name] = cls
        return cls

    return decorator


def _import_builtin_services():
    import geenii.flow.service  # noqa: F401 - registers the built-in services


def list_service_types() -> dict[str, type[FlowService]]:
    _import_builtin_services()
    return dict(sorted(_SERVICE_REGISTRY.items()))


def get_service_class(type_name: str) -> type[FlowService]:
    if ":" in type_name:
        module_name, class_name = type_name.split(":", 1)
        cls = getattr(importlib.import_module(module_name), class_name, None)
        if cls is None:
            raise FlowError(f"Service class '{class_name}' not found in '{module_name}'")
    else:
        _import_builtin_services()
        cls = _SERVICE_REGISTRY.get(type_name)
        if cls is None:
            raise FlowError(f"Unknown service type '{type_name}'")
    if not (inspect.isclass(cls) and issubclass(cls, FlowService)):
        raise FlowError(f"'{type_name}' is not a FlowService")
    return cls


def load_service_file(path: str | Path) -> ServiceSpec:
    path = Path(path)
    text = path.read_text()
    if path.suffix == ".toml":
        data = tomllib.loads(text)
    elif path.suffix == ".json":
        data = json.loads(text)
    else:
        data = yaml.safe_load(text)
    try:
        return ServiceSpec.model_validate(data or {})
    except pydantic.ValidationError as e:
        raise FlowError(f"Invalid service file '{path}': {e}") from None


def load_shared_services(dirs: list[str] | None = None) -> dict[str, ServiceSpec]:
    """Shared service definitions by id (file stem); later dirs override earlier ones. Invalid files are skipped."""
    if dirs is None:
        from geenii.config import flow_service_dirs

        dirs = flow_service_dirs()
    specs: dict[str, ServiceSpec] = {}
    for d in dirs:
        p = Path(d)
        if not p.is_dir():
            continue
        for f in sorted(p.iterdir()):
            if f.is_file() and f.suffix.lower() in SERVICE_FILE_SUFFIXES:
                try:
                    specs[f.stem] = load_service_file(f)
                except Exception as e:
                    logger.warning("Skipping service definition %s: %s", f, e)
    return specs


def shared_service_files(dirs: list[str] | None = None) -> dict[str, str]:
    """Paths of the shared service definitions by id (the one that wins)"""
    if dirs is None:
        from geenii.config import flow_service_dirs

        dirs = flow_service_dirs()
    files: dict[str, str] = {}
    for d in dirs:
        p = Path(d)
        if p.is_dir():
            for f in sorted(p.iterdir()):
                if f.is_file() and f.suffix.lower() in SERVICE_FILE_SUFFIXES:
                    files[f.stem] = str(f)
    return files


class ServiceManager:
    """The services of one run: resolves specs, opens instances lazily and closes them at the end."""

    def __init__(
        self,
        ctx: "FlowContext",
        specs: dict[str, ServiceSpec] | None = None,
        shared: dict[str, ServiceSpec] | Callable[[], dict[str, ServiceSpec]] | None = None,
    ):
        self.ctx = ctx
        self.specs = dict(specs or {})
        self._shared = shared
        self._shared_loaded: dict[str, ServiceSpec] | None = None
        self._instances: dict[str, FlowService] = {}
        self._lock = threading.RLock()
        self._step_locks: dict[str, threading.Lock] = {}

    def shared(self) -> dict[str, ServiceSpec]:
        if self._shared_loaded is None:
            if callable(self._shared):
                self._shared_loaded = self._shared()
            elif self._shared is not None:
                self._shared_loaded = dict(self._shared)
            else:
                self._shared_loaded = load_shared_services()
        return self._shared_loaded

    def spec(self, service_id: str) -> ServiceSpec:
        own = self.specs.get(service_id)
        base = self.shared().get(service_id)
        if own is None and base is None:
            raise FlowError(f"Unknown service '{service_id}'")
        spec = own.merged_over(base) if own is not None and base is not None else (own or base)
        if not spec.type:
            raise FlowError(f"Service '{service_id}' has no type")
        return spec

    def service_class(self, service_id: str) -> type[FlowService]:
        return get_service_class(self.spec(service_id).type)

    def get(self, service_id: str, cls: type[S] | None = None) -> S:
        with self._lock:
            service = self._instances.get(service_id)
            if service is None:
                spec = self.spec(service_id)
                self.ctx.declare(env=spec.env, secrets=spec.secrets)
                service_cls = get_service_class(spec.type)
                config = self.ctx.resolve(spec.config)
                service = service_cls(config, ctx=self.ctx, service_id=service_id)
                service.open()
                self._instances[service_id] = service
        if cls is not None and not isinstance(service, cls):
            raise FlowError(f"Service '{service_id}' is a {type(service).__name__}, not a {cls.__name__}")
        return service

    def values(self, service_id: str) -> dict:
        return self.get(service_id).values()

    def step_lock(self, service_id: str) -> threading.Lock | None:
        """A lock serializing steps that use a non-thread-safe service (None if it's thread-safe)"""
        try:
            cls = self.service_class(service_id)
        except Exception:
            return None
        if cls.thread_safe:
            return None
        with self._lock:
            return self._step_locks.setdefault(service_id, threading.Lock())

    def close_all(self):
        with self._lock:
            instances, self._instances = self._instances, {}
        for service_id, service in instances.items():
            try:
                service.close()
            except Exception as e:
                logger.warning("Closing service '%s' failed: %s", service_id, e)

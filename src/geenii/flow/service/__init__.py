# importing the modules registers the built-in service types
from geenii.flow.service import agentmail, database, docker, github, http, imap, mcp, smtp, ssh, state, webhook  # noqa: F401
from geenii.flow.service.base import (
    FlowService,
    ServiceManager,
    ServiceSpec,
    get_service_class,
    list_service_types,
    load_shared_services,
    register_service,
    service_method,
)

__all__ = [
    "FlowService",
    "ServiceManager",
    "ServiceSpec",
    "get_service_class",
    "list_service_types",
    "load_shared_services",
    "register_service",
    "service_method",
]

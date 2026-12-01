"""
The MCP servers defined in projects (`.geenii/mcp.json`), for project agents.

Kept apart from the servers of the global MCP config (geenii.mcp_config): names only need to be unique in their
project, and the tools are never added to a shared registry. A project's servers are only started while the
project is trusted.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import threading
from collections.abc import Iterable

from geenii import projects
from geenii.mcp_client import McpClient
from geenii.mcp_loader import McpToolLoader
from geenii.projects import Project
from geenii.tool.mcp_tool import McpTool
from geenii.tool.registry import ToolRegistry
from geenii.tools import list_mcp_client_tools

logger = logging.getLogger(__name__)

_lock = threading.RLock()
# by project path and server name; the config is the one the client was created with
_clients: dict[tuple[str, str], tuple[dict, McpClient]] = {}
# by loader key
_configs: dict[str, tuple[str, dict]] = {}
_loader: McpToolLoader | None = None


class ProjectMcpTool(McpTool):
    """A tool of an MCP server defined in a project."""

    def __init__(self, project: Project, name: str, mcp_server_id: str, **kwargs):
        super().__init__(name, mcp_server_id, **kwargs)
        self.project_path = project.path

    def get_client(self) -> McpClient:
        return get_client(self.project_path, self.mcp_server_id)


def get_client(project_path: str, server_name: str) -> McpClient:
    """The client of a project's MCP server, as currently configured. It is kept, with its connection, until the
    server's config changes or the project is no longer trusted (which is why this raises ValueError then)."""
    project = next((p for p in projects.list_projects() if p.path == project_path), None)
    trusted = project is not None and project.trusted and project.exists
    conf = projects.mcp_server_configs(project).get(server_name) if trusted else None
    key = (project_path, server_name)
    with _lock:
        cached_conf, client = _clients.get(key, (None, None))
        if client is not None and conf is not None and cached_conf == conf:
            return client
        _clients.pop(key, None)
        new = McpClient(server_name, conf) if conf is not None else None
        if new is not None:
            _clients[key] = (conf, new)
    if client is not None:
        _close(server_name, client)
    if not trusted:
        raise ValueError(f"Project '{project_path}' is not trusted.")
    if new is None:
        raise ValueError(f"MCP server '{server_name}' is not configured in project '{project_path}'.")
    return new


def _close(server_name: str, client: McpClient) -> None:
    try:
        client.close()
    except Exception as e:
        logger.warning(f"Error closing MCP client for project server '{server_name}': {e}")


def close_clients(keep: Iterable[str] = ()) -> None:
    """Close the clients of all projects, except of those in the directories KEEP."""
    keep = set(keep)
    with _lock:
        closing = {key: _clients.pop(key)[1] for key in list(_clients) if key[0] not in keep}
    for (_, server_name), client in closing.items():
        _close(server_name, client)


def close_untrusted_clients() -> None:
    """To be called when the trusted projects changed."""
    close_clients(keep=[p.path for p in projects.list_projects() if p.trusted])


# registered after the async bridge's own atexit hook, so it runs before the bridge loop is stopped
atexit.register(close_clients)


def _discover(key: str) -> list[dict]:
    server_name, conf = _configs[key]
    return list_mcp_client_tools(McpClient(server_name, conf))


def _get_loader() -> McpToolLoader:
    global _loader
    with _lock:
        if _loader is None:
            _loader = McpToolLoader(discover=_discover)
        return _loader


def shutdown() -> None:
    """Stop the discovery of tools, and close all clients."""
    global _loader
    with _lock:
        loader, _loader = _loader, None
        _configs.clear()
    if loader is not None:
        loader.shutdown()
    close_clients()


def register_tools(
    registry: ToolRegistry, project: Project, server_names: Iterable[str], timeout: float | None = None
) -> list[str]:
    """Register the tools of the given MCP servers of the project, and return the names of these tools.

    Discovery is shared by all agents, until a server's config changes. A server that fails, or is not loaded within
    TIMEOUT seconds overall, is skipped with a warning.
    """
    if not project.trusted:
        raise ValueError(f"Project '{project.path}' is not trusted.")
    configs = projects.mcp_server_configs(project)
    keys = {}
    for name in dict.fromkeys(server_names):
        conf = configs[name]
        digest = hashlib.sha256(json.dumps(conf, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        key = f"{name} of {project.path} ({digest})"
        with _lock:
            _configs[key] = (name, conf)
        keys[key] = name

    names = []
    for key, definitions in _get_loader().wait(keys, timeout=timeout).items():
        for definition in definitions:
            tool = ProjectMcpTool(
                project,
                definition["name"],
                keys[key],
                description=definition.get("description") or "",
                input_schema=definition.get("input_schema") or {},
            )
            registry.register(tool)
            names.append(tool.name)
    return names

"""
MCP service: a connection to an MCP server, opened on first use and closed when the run ends.

    services:
      fs:
        type: mcp
        config:
          server: filesystem          # a server from the geenii MCP config, or:
          # inline: { command: npx, args: [...], env: {...} }
"""

import base64
import logging
from collections.abc import Callable
from typing import Any, ClassVar

import pydantic

from geenii.flow.service.base import FlowService, register_service, service_method

logger = logging.getLogger(__name__)


class McpServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    server: str | None = pydantic.Field(None, description="Name of a server in the geenii MCP config")
    inline: dict[str, Any] | None = pydantic.Field(
        None, description="A server config (command/args/env or url) used instead of a configured server"
    )

    @pydantic.model_validator(mode="after")
    def _one_of(self):
        if bool(self.server) == bool(self.inline):
            raise ValueError("set either `server` or `inline`")
        return self


def call_result_dict(result: Any) -> dict:
    """An MCP CallToolResult as {content, structured, is_error}: text parts joined"""
    texts = []
    for part in getattr(result, "content", None) or []:
        text = getattr(part, "text", None)
        if text is not None:
            texts.append(text)
    return {
        "content": "\n".join(texts),
        "structured": _field(result, "structured_content", "structuredContent"),
        "is_error": bool(_field(result, "is_error", "isError")),
    }


@register_service("mcp")
class McpService(FlowService):
    """An MCP server (from the geenii MCP config, or inline). Call its tools with mcp_tool, read resources with mcp_resource."""

    config_model = McpServiceConfig
    # client factory (server_name, inline_config) -> client with the McpClient methods; tests set it
    client_factory: ClassVar[Callable[[str, dict | None], Any] | None] = None

    def __init__(self, config: dict | None, ctx=None, service_id: str | None = None):
        super().__init__(config, ctx, service_id)
        self.client = None
        self._own_client = False

    @property
    def server_name(self) -> str:
        return self.config.server or self.id or "inline"

    def open(self) -> None:
        if self.client_factory is not None:
            self.client = type(self).client_factory(self.server_name, self.config.inline)
            self._own_client = True
            return
        from geenii.mcp_client import McpClient

        if self.config.server:
            from geenii.mcp_config import get_mcp_config_for_server

            server_config = get_mcp_config_for_server(self.config.server, compile=True)
            if server_config is None:
                raise ValueError(f"MCP server '{self.config.server}' is not configured")
        else:
            server_config = dict(self.config.inline)
        # a private client: its connection belongs to this run and is closed with it
        self.client = McpClient(self.server_name, server_config)
        self._own_client = True

    def close(self) -> None:
        if self.client is not None and self._own_client:
            try:
                self.client.close()
            except Exception as e:
                logger.warning("Closing MCP service '%s' failed: %s", self.server_name, e)
        self.client = None

    def values(self) -> dict:
        return {"server": self.server_name}

    def describe(self) -> dict:
        return {"type": "mcp", "server": self.server_name, "inline": self.config.inline is not None}

    @service_method
    def list_tools(self) -> list[dict]:
        return [_dump(t) for t in self.client.list_tools()]

    @service_method
    def call_tool(self, tool: str, arguments: dict | None = None) -> dict:
        return call_result_dict(self.client.call_tool(tool, arguments or {}))

    @service_method
    def list_resources(self) -> list[dict]:
        return [_dump(r) for r in self.client.list_resources()]

    @service_method
    def read_resource(self, uri: str) -> dict:
        """{uri, text} for text resources, {uri, base64} for binary ones"""
        data = self.client.get_resource_content(uri)
        if data is None:
            raise ValueError(f"Resource '{uri}' not found or has several parts")
        try:
            return {"uri": uri, "text": data.decode("utf-8")}
        except UnicodeDecodeError:
            return {"uri": uri, "base64": base64.b64encode(data).decode("ascii")}


def _field(obj: Any, name: str, legacy: str) -> Any:
    """A field of an MCP result by its current name, or its name in older MCP SDKs"""
    return getattr(obj, name) if hasattr(obj, name) else getattr(obj, legacy, None)


def _dump(value: Any) -> Any:
    return value.model_dump() if hasattr(value, "model_dump") else value

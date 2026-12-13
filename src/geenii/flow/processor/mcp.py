from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor
from geenii.flow.policy import FlowPolicy, approve_tool_call, mcp_tool_name
from geenii.flow.service.mcp import McpService


class McpAddress(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    service: str | None = pydantic.Field(None, description="Id of an mcp service of the flow (or a shared one)")
    server: str | None = pydantic.Field(None, description="Name of a server in the geenii MCP config")

    @pydantic.model_validator(mode="after")
    def _one_of(self):
        if bool(self.service) == bool(self.server):
            raise ValueError("set either `service` or `server`")
        return self


def mcp_service(ctx: FlowContext, c: McpAddress) -> McpService:
    """The step's MCP service: a service of the run, or a run service for a configured server"""
    if c.service:
        return ctx.service(c.service, McpService)
    service_id = f"mcp:{c.server}"
    if service_id not in ctx.services.specs:
        from geenii.flow.service.base import ServiceSpec

        with ctx.services._lock:
            ctx.services.specs.setdefault(service_id, ServiceSpec(type="mcp", config={"server": c.server}))
    return ctx.service(service_id, McpService)


class McpToolConfig(McpAddress):
    tool: str = pydantic.Field(..., description="Name of the tool on the server")
    arguments: dict[str, Any] = {}
    approve: bool = pydantic.Field(False, description="Ask for approval before the call, even if the policy allows it")
    policy: FlowPolicy | None = pydantic.Field(None, description="Narrows the flow's tool policy for this step")
    fail_on_error: bool = pydantic.Field(True, description="Fail the step if the tool reports an error")


class McpToolOutput(pydantic.BaseModel):
    content: str = ""
    structured: Any = None
    is_error: bool = False


@register_processor("mcp_tool")
class McpToolProcessor(FlowProcessor):
    """
    Calls a tool on an MCP server (an mcp service, or a server of the geenii MCP config).

    The policy name of the tool is "mcp:<server>/<tool>". Output: text content, structured content, is_error.
    """

    config_model = McpToolConfig
    output_model = McpToolOutput
    title = "MCP tool"
    category = "ai"
    icon = "server"

    def process(self, input_data: Any, ctx: FlowContext):
        c: McpToolConfig = self.config
        service = mcp_service(ctx, c)
        name = mcp_tool_name(service.server_name, c.tool)
        decision, approved = approve_tool_call(ctx, name, c.arguments, ctx.policy, c.policy, ask=c.approve)
        ctx.emit("tool_call", {"tool": name, "arguments": c.arguments, "decision": decision, "approved": approved})
        if not approved:
            raise PermissionError(f"The call of tool '{name}' was {'denied' if decision == 'deny' else 'rejected'}")
        yield StepEvent("log", f"Calling {name}")
        result = service.call_tool(c.tool, c.arguments)
        if result["is_error"] and c.fail_on_error:
            raise RuntimeError(f"MCP tool '{name}' failed: {result['content']}")
        return result


class McpResourceConfig(McpAddress):
    uri: str = pydantic.Field(..., description="URI of the resource")


class McpResourceOutput(pydantic.BaseModel):
    uri: str
    text: str | None = None
    base64: str | None = None


@register_processor("mcp_resource")
class McpResourceProcessor(FlowProcessor):
    """Reads a resource from an MCP server (same addressing as mcp_tool). Text resources become `text`, others `base64`."""

    config_model = McpResourceConfig
    output_model = McpResourceOutput
    title = "MCP resource"
    category = "ai"
    icon = "file-down"

    def process(self, input_data: Any, ctx: FlowContext):
        c: McpResourceConfig = self.config
        service = mcp_service(ctx, c)
        yield StepEvent("log", f"Reading {c.uri} from {service.server_name}")
        return service.read_resource(c.uri)

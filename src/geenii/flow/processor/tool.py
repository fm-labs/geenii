from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor
from geenii.flow.policy import FlowPolicy, approve_tool_call, tool_name_aliases


class ToolConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    tool: str = pydantic.Field(
        ..., description='Tool name (e.g. "read", "web_fetch", a plugin tool, or "mcp:<server>/<tool>")'
    )
    arguments: dict[str, Any] = {}
    approve: bool = pydantic.Field(False, description="Ask for approval before the call, even if the policy allows it")
    policy: FlowPolicy | None = pydantic.Field(None, description="Narrows the flow's tool policy for this step")
    cwd: str | None = pydantic.Field(None, description="Working directory of the call")
    fail_on_error: bool = pydantic.Field(True, description="Fail the step if the tool reports an error")


class ToolOutput(pydantic.BaseModel):
    text: str = ""
    data: Any = None
    is_error: bool = False


def find_tool(name: str):
    """A tool by name: a built-in tool (read, write, bash, web_fetch), a plugin tool or an MCP tool"""
    from geenii.tool.mcp_tool import McpTool
    from geenii.tool.registry import ToolRegistry
    from geenii.tools import init_builtin_os_tools, init_builtin_webtools

    for alias in tool_name_aliases(name):
        if alias.startswith("mcp__"):
            server, _, tool = alias[len("mcp__") :].partition("__")
            return McpTool(name=tool, mcp_server_id=server)
    registry = ToolRegistry()
    init_builtin_os_tools(registry)
    init_builtin_webtools(registry)
    if registry.has(name):
        return registry.get(name)
    from geenii.plugins import plugin_tools

    plugins = plugin_tools()
    if plugins.has(name):
        return plugins.get(name)
    raise ValueError(f"Unknown tool '{name}'")


@register_processor("tool")
class ToolProcessor(FlowProcessor):
    """
    Calls a tool (built-in, plugin or MCP) with the given arguments; the output is the tool result.

    The flow's tool policy applies if the flow or step has one; `approve: true` asks first.
    """

    config_model = ToolConfig
    output_model = ToolOutput
    title = "Call a tool"
    category = "ai"
    icon = "wrench"

    def process(self, input_data: Any, ctx: FlowContext):
        from geenii.tools import invoke_tool

        c: ToolConfig = self.config
        decision, approved = approve_tool_call(ctx, c.tool, c.arguments, ctx.policy, c.policy, ask=c.approve)
        ctx.emit("tool_call", {"tool": c.tool, "arguments": c.arguments, "decision": decision, "approved": approved})
        if not approved:
            raise PermissionError(f"The call of tool '{c.tool}' was {'denied' if decision == 'deny' else 'rejected'}")
        tool = find_tool(c.tool)
        yield StepEvent("log", f"Calling {c.tool}")
        result = invoke_tool(
            tool,
            c.arguments,
            env=ctx.env_values(),
            cwd=c.cwd,
            caller_id=f"flow:{ctx.flow_name}:{ctx.step_id}",
            secret_keys=set(ctx.secret_decls),
        )
        if result.is_error and c.fail_on_error:
            raise RuntimeError(f"Tool '{c.tool}' failed: {result.text}")
        return ToolOutput(text=result.text or "", data=result.structured_content, is_error=result.is_error)

"""
Workflow policy: which tools agent, tool and MCP steps may call.

    policy:
      tools:
        allow: [read_file, "mcp:fs/*"]     # run without asking
        ask:   ["mcp:github/create_*"]     # needs approval (an interaction)
        deny:  ["*"]                       # refused

Rules match tool names by glob. Precedence is deny > ask > allow, and unmatched
tools are denied. A step may narrow the flow policy with its own `policy`, never
widen it: the stricter of both decisions wins.
"""

import fnmatch
import logging
import re
from typing import TYPE_CHECKING, Any, Literal

import pydantic

from geenii.flow.errors import FlowSuspended
from geenii.flow.interaction import Interaction
from geenii.hitl import HumanInTheLoopController

if TYPE_CHECKING:
    from geenii.flow.flow import StepContext

logger = logging.getLogger(__name__)

Decision = Literal["allow", "ask", "deny"]
_STRICTNESS = {"allow": 0, "ask": 1, "deny": 2}


class ToolRules(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    allow: list[str] = []
    ask: list[str] = []
    deny: list[str] = []

    def decide(self, tool_name: str) -> Decision:
        names = tool_name_aliases(tool_name)

        def matches(patterns: list[str]) -> bool:
            return any(fnmatch.fnmatchcase(n, p) for n in names for p in patterns)

        if matches(self.deny):
            return "deny"
        if matches(self.ask):
            return "ask"
        if matches(self.allow):
            return "allow"
        return "deny"


_MCP_REGISTRY_NAME = re.compile(r"^mcp__(.+?)__(.+)$")
_MCP_NAME = re.compile(r"^mcp:([^/]+)/(.+)$")


def mcp_tool_name(server: str, tool: str) -> str:
    """The name policies use for a tool of an MCP server: mcp:<server>/<tool>"""
    return f"mcp:{server}/{tool}"


def tool_name_aliases(tool_name: str) -> list[str]:
    """
    The names a policy rule can match for a tool: the name itself, and for MCP tools both
    "mcp:<server>/<tool>" and the agent tool registry's "mcp__<server>__<tool>".
    """
    names = [tool_name]
    if m := _MCP_REGISTRY_NAME.match(tool_name):
        names.append(mcp_tool_name(m.group(1), m.group(2)))
    elif m := _MCP_NAME.match(tool_name):
        names.append(f"mcp__{m.group(1)}__{m.group(2)}")
    return names


class FlowPolicy(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    tools: ToolRules = ToolRules()


def stricter(*decisions: Decision) -> Decision:
    return max(decisions, key=lambda d: _STRICTNESS[d])


def decide(tool_name: str, *policies: FlowPolicy | None) -> Decision:
    """The decision for a tool under the flow policy and any narrowing step policies (None: no policy = deny)"""
    return stricter(*((p or FlowPolicy()).tools.decide(tool_name) for p in policies))


def approve_tool_call(
    ctx: "StepContext",
    tool_name: str,
    arguments: Any,
    *policies: FlowPolicy | None,
    ask: bool = False,
    timeout: float | None = 300,
    call_id: str | None = None,
) -> tuple[Decision, bool]:
    """
    Decide a tool call of a step and ask if needed. Returns (decision, approved).
    For steps that name the tool themselves (tool, mcp_tool): without any policy the call is
    allowed (the flow author chose the tool). ask=True asks even if the policy allows it.
    """
    given = [p for p in policies if p is not None]
    decision: Decision = decide(tool_name, *given) if given else "allow"
    if ask and decision == "allow":
        decision = "ask"
    approved = decision == "allow"
    if decision == "ask":
        interaction = Interaction(
            id=f"tool:{call_id}" if call_id else "tool",
            kind="approve",
            prompt=f"Allow the tool call {tool_name}({_short(arguments)})?",
            timeout=timeout,
            tool={"name": tool_name, "arguments": arguments},
        )
        approved = bool(ctx.interact(interaction))
    return decision, approved


class FlowPolicyHitlController(HumanInTheLoopController):
    """
    Approves tool calls of a step from the workflow policy.

    `ask` asks through the step context: a live responder (CLI) answers right
    away; in a runner that can deliver answers live (daemon), the step blocks
    until the interaction is answered or times out. The run never suspends in
    the middle of an agent turn (a replayed LLM turn doesn't make the same
    calls): if nobody can answer, the call is denied.
    """

    def __init__(self, ctx: "StepContext", *policies: FlowPolicy | None, timeout: float | None = 300):
        self.ctx = ctx
        self.policies = policies or (None,)
        self.timeout = timeout

    def request_tool_execution(self, tool_name: str, arguments: dict, call_id: str) -> bool:
        decision = decide(tool_name, *self.policies)
        approved = decision == "allow"
        if decision == "ask":
            interaction = Interaction(
                id=f"{self.ctx.key}:tool:{call_id}",
                kind="approve",
                prompt=f"Allow the tool call {tool_name}({_short(arguments)})?",
                timeout=self.timeout,
                default=False,
                tool={"name": tool_name, "arguments": arguments},
            )
            try:
                approved = bool(self.ctx.interact(interaction, block=True))
            except FlowSuspended:
                self.ctx.warn(f"Nobody can approve the call of tool '{tool_name}'; denied")
                approved = False
        self.ctx.emit(
            "tool_call",
            {"tool": tool_name, "arguments": arguments, "decision": decision, "approved": approved},
        )
        return approved


def _short(arguments: Any, limit: int = 200) -> str:
    text = str(arguments)
    return text if len(text) <= limit else text[:limit] + "..."

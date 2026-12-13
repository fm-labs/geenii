import fnmatch
import json
from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor
from geenii.flow.policy import FlowPolicy, FlowPolicyHitlController
from geenii.flow.processor.llm import input_as_text


class AgentConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    agent: str = pydantic.Field(..., description="Name of the agent (from the agent registry)")
    prompt: str | None = pydantic.Field(None, description="The task; default: the step input as text")
    model: str | None = pydantic.Field(None, description="Use this model instead of the agent's")
    tools: list[str] | None = pydantic.Field(None, description="Only these of the agent's tools (globs)")
    policy: FlowPolicy | None = pydantic.Field(None, description="Narrows the flow's tool policy for this step")
    max_turns: int | None = pydantic.Field(None, ge=1, description="Maximum number of model calls / tool rounds")
    approval_timeout: float | None = pydantic.Field(300, description="Seconds to wait for an `ask` approval")


class AgentOutput(pydantic.BaseModel):
    text: str = ""
    data: Any = None
    messages: list[dict] = []
    usage: dict | None = None


def agent_spec(name: str):
    """The spec of an agent by name: registered, from a plugin, or the default agent"""
    from geenii.agent.base import DEFAULT_AGENT_SYSTEM_PROMPT
    from geenii.agent.registry import AgentSpec
    from geenii.config import DEFAULT_COMPLETION_MODEL
    from geenii.g import get_agent_registry
    from geenii.plugins import plugin_agents

    spec = get_agent_registry().get_config(name) or plugin_agents().get(name)
    if spec is not None:
        return spec.model_copy(deep=True)
    if name == "default":
        return AgentSpec(
            name="default", model=DEFAULT_COMPLETION_MODEL, system=DEFAULT_AGENT_SYSTEM_PROMPT, scope="global"
        )
    raise ValueError(f"Unknown agent '{name}'")


def final_answer(messages: list) -> tuple[str, Any]:
    """The agent's last answer: (text, data from a JSON part)"""
    from geenii.chat_models import JsonContent, TextContent
    from geenii.datamodels import ModelMessage, SystemMessage

    for msg in reversed(messages):
        if isinstance(msg, ModelMessage) and msg.role == "assistant":
            data = next((p.data for p in msg.content if isinstance(p, JsonContent)), None)
            text = "\n".join(p.text for p in msg.content if isinstance(p, TextContent)).strip()
            if data is not None or text:
                return text or json.dumps(data, ensure_ascii=False), data
        elif isinstance(msg, SystemMessage) and msg.level == "error":
            raise RuntimeError(msg.to_text().strip() or "The agent failed")
    return "", None


@register_processor("agent")
class AgentProcessor(FlowProcessor):
    """
    Runs an agent on a task until it answers; its tool calls follow the flow's tool policy.

    One turn: the agent works until it answers. The step's `policy` narrows the flow policy; without
    any policy every tool call is denied.
    Agent messages are streamed as step.data events. Output: final text, JSON data, messages, usage.
    """

    config_model = AgentConfig
    output_model = AgentOutput
    title = "Agent"
    category = "ai"
    icon = "bot"

    def process(self, input_data: Any, ctx: FlowContext):
        from geenii.g import init_agent
        from geenii.memory import ShortTermChatMemory

        c: AgentConfig = self.config
        prompt = c.prompt if c.prompt is not None else input_as_text(input_data)
        if not prompt.strip():
            raise ValueError("The prompt is empty (set `prompt` or pass an input)")
        spec = agent_spec(c.agent)
        if c.tools is not None:
            spec.tools = [t for t in spec.tools or [] if any(fnmatch.fnmatchcase(t, p) for p in c.tools)]
        if ctx.policy is None and c.policy is None:
            ctx.warn(f"Step '{ctx.step_id}': no tool policy; the agent's tool calls are denied")
        hitl = FlowPolicyHitlController(ctx, ctx.policy, c.policy, timeout=c.approval_timeout)
        agent = init_agent(
            spec, context_id=f"{ctx.id}-{ctx.key}", model=c.model, memory=ShortTermChatMemory(), hitl=hitl
        )
        if c.max_turns:
            agent.MAX_TASKS = c.max_turns
        yield StepEvent("log", f"Agent '{c.agent}' ({agent.model}) is working")
        messages = []
        for msg in agent.process(prompt):
            messages.append(msg)
            yield StepEvent("data", _message_dict(msg))
            if ctx.stopping:
                break
        usage = agent.usage.model_dump(exclude_none=True) if agent.usage else None
        ctx.emit("llm", {"model": agent.model, "usage": usage, "calls": agent.model_calls})
        text, data = final_answer(messages)
        return AgentOutput(text=text, data=data, messages=[_message_dict(m) for m in messages], usage=usage)


def _message_dict(msg: Any) -> dict:
    if isinstance(msg, pydantic.BaseModel):
        return msg.model_dump(mode="json", exclude_none=True)
    return {"type": type(msg).__name__, "text": str(msg)}

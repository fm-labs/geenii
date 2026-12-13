from __future__ import annotations

import copy
from typing import ClassVar, Iterator

from geenii.agent.base import BaseAgentTask, BaseTask
from geenii.agent.base_agent import BaseAgent
from geenii.agent.tasks import _complete, logger, LLMTask
from geenii.agent.task.handoff import HandoffTask
from geenii.chat_models import JsonContent, TextContent
from geenii.datamodels import ModelMessage, ChatCompletionRequest
from geenii.g import get_agent_registry
from geenii.utils.json_util import parse_json_safe

MIN_CONFIDENCE = 0.4

class FindBestAgentTask(BaseAgentTask):
    """Find the best-suitable agent to handle the current conversation based on the current message and context"""

    SYSTEM_PROMPT = """
    You are an agent router. Read the user's request (plus any conversation context) and choose the single agent from the provided list best able to handle it.

    Each agent appears on its own line in this format:
      <name>: <description> using Tools: <tools>, Skills: <skills>

    Selection rules:
    - Choose exactly one agent whose description, tools, and skills match what the user is asking for.
    - If the user mentions a specific agent, choose the one that matches what the user is asking for.
    - The "agent" value MUST be copied verbatim from a listed <name>. Never invent, translate, abbreviate, or reformat a name.
    - Match on capability, not surface keywords: prefer the agent whose tools/skills can actually fulfill the task over one that merely shares vocabulary with it.
    - Use conversation context to resolve follow-ups and pronouns ("do it again", "now translate that") that only make sense given prior turns.
    - If two agents fit equally well, choose the more specialized one; break any remaining tie by choosing the earlier-listed agent.
    - If no listed agent can reasonably handle the request, set "agent" to "NONE".

    Confidence (0.0-1.0):
    - 0.85-1.0: exactly one agent clearly fits.
    - 0.5-0.85: a fit exists but is partial or competes with another agent.
    - < 0.5: weak/uncertain match, or you chose "NONE".

    Output:
    - Respond with ONLY the JSON object below. No prose, no markdown, no code fences.
    - "reason": one sentence (<= 30 words) stating which specific tools, skills, or capabilities of the chosen agent make it the right fit.

    {
      "agent": "<exact agent name or NONE>",
      "confidence": <float 0.0-1.0>,
      "reason": "<which agent capabilities match the request>"
    }
    """.strip()

    OUTPUT_SCHEMA: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "agent": {"type": "string", "description": "Selected agent name"},
            "confidence": {"type": "number", "description": "Confidence score 0.0-1.0"},
            "reason": {
                "type": "string",
                "description": "Reason for selecting the agent",
            },
        },
        "required": ["agent", "confidence", "reason"],
        "additionalProperties": False,
    }

    def __init__(self, agent: BaseAgent, prompt: str):
        super().__init__(agent)
        self.prompt = prompt
        self.agent_registry = get_agent_registry()

    def execute(self) -> Iterator[ModelMessage | BaseTask]:
        def format_agent(agent) -> str:
            tools = ", ".join(agent.tools) if agent.tools else "none"
            skills = ", ".join(agent.skills) if agent.skills else "none"
            desc = (agent.description or "No description available.").strip().rstrip(".")
            return f"[{agent.name}]\n  purpose: {desc}\n  tools: {tools}\n  skills: {skills}"

        agents_str = "\n".join(format_agent(a) for a in self.agent_registry.configs.values())
        agent_names = self.agent.subagents
        if "*" in agent_names:
            agent_names = ([a.name for a in self.agent_registry.configs.values() if a.name != "default"])
        agent_names += ["NONE"]
        agents_str += "\n\nValid agent names:\n" + ", ".join(agent_names)

        output_schema = copy.deepcopy(self.OUTPUT_SCHEMA)
        output_schema["properties"]["agent"] = {"type": "string", "enum": agent_names}

        request = ChatCompletionRequest(
            model=self.agent.model,
            model_parameters={"temperature": 0.1, "max_tokens": 512},
            system=[self.SYSTEM_PROMPT, f"Available agents:\n{agents_str}"],
            prompt=self.prompt,
            messages=[],
            output_format="json",
            output_schema=output_schema,
            max_tokens=512,
            temperature=0.1,
            context_id=self.agent.context_id,  # attributes the usage to the conversation
        )
        response = _complete(self.agent, request, task="agent_select")
        logger.info(f"Received model response for agent selection with {len(response.output)} content parts.")

        selected_agent, confidence, reason = None, 0.0, ""
        if response.output:
            first = response.output[0]
            if isinstance(first, JsonContent):
                output = first.data
            elif isinstance(first, TextContent):
                output = parse_json_safe(first.text)
            else:
                output = None

            logger.info(output)
            if output and isinstance(output.get("agent"), str):
                raw = output["agent"].strip()
                confidence = output.get("confidence", 0.0)
                reason = output.get("reason", "")

                # None for "NONE" or hallucinated names
                # names the model is actually allowed to return -> canonical form
                valid_agents = {
                    a.name.strip().lower(): a.name for a in self.agent_registry.configs.values() if a.name != "default"
                }
                canonical = valid_agents.get(raw.lower())
                if canonical:
                    selected_agent = canonical
                else:
                    logger.warning(f"Agent selector returned unlisted agent '{raw}'; no handoff.")

        if selected_agent and confidence < MIN_CONFIDENCE:
            logger.info(f"Confidence {confidence} below {MIN_CONFIDENCE}; no handoff.")
            selected_agent = None

        if selected_agent:
            yield ModelMessage(
                role="assistant",
                content=[
                    TextContent(text=f"Selected agent: {selected_agent} (confidence: {confidence}). Reason: {reason}")
                ],
            )
            yield HandoffTask(self.agent, target_agent_name=selected_agent, prompt=self.prompt)

        else:
            yield ModelMessage(
                role="assistant",
                content=[
                    TextContent(text="No suitable agent found. Trying to process the prompt with the current agent.")
                ],
            )
            yield LLMTask(self.agent, message=self.prompt)  # fallback to processing the prompt with the current agent

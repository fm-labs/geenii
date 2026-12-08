from __future__ import annotations

from typing import ClassVar, Iterator

from geenii.agent.base import BaseAgentTask, BaseTask
from geenii.agent.base_agent import BaseAgent
from geenii.agent.tasks import logger, _complete
from geenii.chat_models import JsonContent, TextContent
from geenii.datamodels import ModelMessage, ChatCompletionRequest
from geenii.utils.json_util import parse_json_safe


class FindBestSkillTask(BaseAgentTask):
    """Find the best-suitable skill to handle the current conversation based on the current message and context"""

    SYSTEM_PROMPT = """
    You are specialized in selecting the best skill from a list to fulfill a task. Given a user prompt and conversation context, you must:
    1. Select the best-fit skill from the provided list.
    2. Provide a brief rationale for your choice.

    The list includes a brief description of each skill's capabilities and purpose to help you make an informed decision.
    Format:
    - <skill_name>: <brief description of the skill's purpose>

    Rules:
    - Always select the skill that is best suited to handle the user's request based on its capabilities and the conversation context.
    - Only produce a final answer with the selected skill's name and rationale. Do not list multiple skills or provide any other information.

    Always respond with valid JSON in exactly this shape:
    {
      "skill":       "<skill_name>",
      "confidence":   <0.0-1.0>,
      "rationale":    "<brief explanation of why this skill is the best fit>"
    }

    If no skill fits well, pick the closest option or 'NONE' and lower the confidence score.
    """.strip()

    OUTPUT_SCHEMA: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "skill": {"type": "string"},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "rationale": {"type": "string"},
        },
        "required": ["skill", "confidence", "rationale"],
        "additionalProperties": False,
    }

    def __init__(self, agent: BaseAgent, prompt: str, suggested: str | None = None):
        super().__init__(agent)
        self.prompt = prompt
        self.suggested = suggested  # pre-selected skills

    def _activate_skills(self, skill_names: list[str]):
        self.agent.active_skills = skill_names
        # from geenii.skills import register_skill_scripts
        # for skill_name in skill_names:
        #     skill = self.agent.skills.get(skill_name)
        #     if skill:
        #         registered = register_skill_scripts(skill, self.agent.tools)
        #         self.agent.allowed_tools.update(registered)

    def execute(self) -> Iterator[ModelMessage | BaseTask]:

        if len(self.agent.skills.skills) == 0:
            logger.info("No skills available.")
            return

        elif len(self.agent.skills.skills) == 1:
            selected_skill = self.agent.skills.names().pop()
            self._activate_skills([selected_skill])
            logger.info("Selected skill the only skill: %s", selected_skill)
            return

        if self.suggested and len(self.suggested) == 1:
            selected_skill = self.suggested[0]
            self._activate_skills([selected_skill])
            logger.info("Selected skill from pre-selection: %s", selected_skill)
            return

        triggered = self.agent.skills.match_triggers(self.prompt)
        if triggered:
            self._activate_skills(triggered)
            logger.info("Skills activated via triggers: %s", triggered)
            return

        available_skills = []
        for skill_name in self.agent.skills.names():
            skill = self.agent.skills.get(skill_name)
            if not skill:
                continue
            description = skill.description or "No description available."
            # tools = ",".join(skill.tools) if skill.tools else "No tools"
            skill_info = f"{skill_name}: {description}"
            available_skills.append(skill_info)

        skills_str = "\n - ".join(available_skills)
        request = ChatCompletionRequest(
            model=self.agent.model,
            model_parameters={"temperature": 0.1, "max_tokens": 512},
            system=[self.SYSTEM_PROMPT, f"Available skills:\n{skills_str}"],
            prompt=self.prompt,
            messages=[],
            output_format="json",
            output_schema=self.OUTPUT_SCHEMA,
            context_id=self.agent.context_id,  # attributes the usage to the conversation
        )
        response = _complete(self.agent, request, task="skill_select")
        logger.info(f"Received model response for agent selection with {len(response.output)} content parts.")

        selected_skill: str | None = None
        if len(response.output) > 0:
            parsed = None
            if isinstance(response.output[0], JsonContent):
                parsed = response.output[0].data
            if isinstance(response.output[0], TextContent):
                parsed = parse_json_safe(response.output[0].text)

            logger.info(parsed)
            if parsed and "skill" in parsed and isinstance(parsed["skill"], str):
                selected_skill = parsed["skill"]
                logger.info(
                    f"Agent selector selected agent: {selected_skill} with confidence {parsed.get('confidence', 'N/A')}. Rationale: {parsed.get('rationale', 'N/A')}"
                )

            if selected_skill and selected_skill.strip().lower() == "none":
                selected_skill = None

            if selected_skill:
                yield ModelMessage(
                    role="assistant",
                    content=[
                        TextContent(
                            text=f"Selected skill: {selected_skill} with confidence {parsed.get('confidence', 'N/A')}. Rationale: {parsed.get('rationale', 'N/A')}"
                        )
                    ],
                )
            else:
                yield ModelMessage(
                    role="assistant",
                    content=[
                        TextContent(
                            text="No suitable skill found. Trying to process the prompt without a special skill."
                        )
                    ],
                )
            self._activate_skills([selected_skill] if selected_skill else [])

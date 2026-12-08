from __future__ import annotations

from typing import Iterator

from geenii.agent.base import BaseAgentTask, BaseTask
from geenii.agent.base_agent import BaseAgent
from geenii.agent.tasks import logger
from geenii.chat_models import TextContent
from geenii.datamodels import ModelMessage, SystemMessage


class ActivateSkillTask(BaseAgentTask):
    def __init__(self, agent: BaseAgent, skill_name: str, prompt: str):
        super().__init__(agent)
        self.prompt = prompt
        self.skill_name = skill_name

    def execute(self) -> Iterator[ModelMessage | SystemMessage | BaseTask]:
        skill = self.agent.skills.load(self.skill_name)
        if not skill:
            yield SystemMessage(
                level="info",
                content=[TextContent(text=f"Skill '{self.skill_name}' could not be found.")],
            )
            return
        logger.info("Activating skill %s", skill.name)
        self.agent.active_skills.append(self.skill_name)

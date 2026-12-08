from __future__ import annotations

from typing import Iterator

from geenii.agent.base import BaseAgentTask
from geenii.agent.base_agent import BaseAgent
from geenii.chat_models import TextContent
from geenii.datamodels import ModelMessage
from geenii.g import init_agent_by_name


class HandoffTask(BaseAgentTask):
    """Task to hand off the conversation to another agent or agent"""

    def __init__(self, agent: BaseAgent, target_agent_name: str, prompt: str | None = None):
        super().__init__(agent)
        self.target_agent_name = target_agent_name
        self.prompt = prompt or f"Handing off the conversation to {target_agent_name}."

        sub = init_agent_by_name(target_agent_name, cwd=self.agent.cwd)
        if not sub:
            raise ValueError(f"Target agent '{target_agent_name}' not found for handoff.")
        self.sub = sub
        self.sub._hitl = self.agent._hitl  # share the same human-in-the-loop handler

    def execute(self) -> Iterator[ModelMessage]:
        msg = ModelMessage(
            role="assistant",
            content=[TextContent(text=f"Handing off conversation to {self.target_agent_name}.")],
        )
        self.agent.add_to_history(msg)

        # todo transfer conversation context and message history
        # self.sub.message_history.extend(list(self.agent.message_history[-6:]))  # transfer last 6 messages as context

        try:
            for msg in self.sub.process(self.prompt):
                yield msg
        finally:
            # the sub-agent's model calls count towards this agent, even if the handoff ends early
            self.agent.record_usage(self.sub.usage, calls=self.sub.model_calls)

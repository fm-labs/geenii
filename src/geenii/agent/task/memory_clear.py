from __future__ import annotations

from typing import Iterator

from geenii.agent.base import BaseAgentTask
from geenii.agent.base_agent import BaseAgent
from geenii.datamodels import ModelMessage, SystemMessage


class ClearMemoryTask(BaseAgentTask):
    """Clear the agent's memory."""

    def __init__(self, agent: BaseAgent):
        super().__init__(agent)

    def execute(self) -> Iterator[ModelMessage | SystemMessage]:

        self.agent.memory.clear()
        self.agent.message_history.clear()
        yield SystemMessage.from_text("Cleared memory")

        return
        yield  # unreachable; makes execute() a generator for the task loop

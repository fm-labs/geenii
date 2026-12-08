from __future__ import annotations

import copy
from typing import ClassVar, Iterator

from geenii.agent.base import BaseAgentTask
from geenii.agent.base_agent import BaseAgent
from geenii.agent.tasks import _complete, logger
from geenii.chat_models import JsonContent, TextContent
from geenii.datamodels import ModelMessage, ChatCompletionRequest
from geenii.tool.registry import ToolRegistry
from geenii.utils.json_util import parse_json_safe


class ToolFilterTask(BaseAgentTask):
    """Task to find the best-suitable tool to call based on the current message and context"""

    SYSTEM_PROMPT = """
    You are an AI tool orchestrator. Given a user prompt you must:
    1. Select the best-fit tool(s) from the provided list.
    2. Add a confidence score for the tool match probability.

    Always respond with valid JSON in exactly this shape:
    {
      "tools":       ["<tool>", ...],
      "confidence":   <0.0-1.0>
    }

    If nothing fits well, pick the closest options and lower the confidence score.
    """.strip()

    OUTPUT_SCHEMA: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "tools": {"type": "array", "items": {"type": "string"}},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        },
        "required": ["tools", "confidence"],
        "additionalProperties": False,
    }

    def __init__(self, agent: BaseAgent, prompt: str, tool_registry: ToolRegistry):
        super().__init__(agent)
        self.prompt = prompt
        self.tool_registry = tool_registry

    def execute(self) -> Iterator[ModelMessage]:

        tools_str = "\n".join(
            [
                f"- {tool_name}: {self.tool_registry.get_tool_description(tool_name)}"
                for tool_name in self.tool_registry.list_tool_names()
            ]
        )

        output_schema = copy.deepcopy(self.OUTPUT_SCHEMA)
        # inject the tool names as enums in the schema
        tools_schema = output_schema["properties"]["tools"]
        tools_schema["items"]["enum"] = list(self.tool_registry.list_tool_names())
        tools_schema["uniqueItems"] = True
        tools_schema["minItems"] = 1

        request = ChatCompletionRequest(
            model=self.agent.model,
            model_parameters={"temperature": 0.1, "max_tokens": 512},
            system=[self.SYSTEM_PROMPT, f"Available tools:\n{tools_str}"],
            prompt=self.prompt,
            messages=[],
            output_format="json",
            output_schema=output_schema,
            # tools=tool_names,
            context_id=self.agent.context_id,  # attributes the usage to the conversation
        )
        response = _complete(self.agent, request, task="tool_filter")
        logger.info(f"Received model response for tool filtering with {len(response.output)} content parts.")
        selected_tools = []
        if len(response.output) > 0:
            if isinstance(response.output[0], JsonContent):
                output = response.output[0].data
                if output and "tools" in output and isinstance(output["tools"], list):
                    selected_tools = output["tools"]
                    logger.info(
                        f"Tool filter selected tools: {selected_tools} with confidence {output.get('confidence', 'N/A')}"
                    )
            if isinstance(response.output[0], TextContent):
                output = parse_json_safe(response.output[0].text)
                if output and "tools" in output and isinstance(output["tools"], list):
                    selected_tools = output["tools"]
                    logger.info(
                        f"Tool filter selected tools: {selected_tools} with confidence {output.get('confidence', 'N/A')}"
                    )

        # now update the agent's tool registry to only allow the selected tools for the next LLM response
        # self.agent.set_allowed_tools(selected_tools)
        # yield WizModMessage(self.agent, allowed_tools=selected_tools)

        # yield a no-op message just to trigger the next step in the process
        yield ModelMessage(
            role="assistant",
            content=[TextContent(text=f"Selected tools: {', '.join(selected_tools)}")],
        )

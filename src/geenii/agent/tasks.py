from __future__ import annotations

import logging
from collections.abc import Generator, Iterator
from typing import TYPE_CHECKING

from geenii.tool.common import ToolCallResult
from geenii.tool.mcp_tool import McpTool
from geenii.tools import invoke_tool

if TYPE_CHECKING:
    from geenii.agent.base_agent import BaseAgent

from geenii.agent.base import BaseAgentTask, message_to_prompt
from geenii.ai import generate_chat_completion
from geenii.chat_models import (
    ContentPart,
    TextContent,
    ToolCallContent,
    ToolCallResultContent,
    UserInteractionContent,
)
from geenii.datamodels import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ModelMessage,
)
from geenii.tool.registry import ToolRegistry
from geenii.tool.tool_filter import ToolFilterSet

logger = logging.getLogger(__name__)


def _is_interaction_message(msg) -> bool:
    return isinstance(msg, ModelMessage) and any(isinstance(p, UserInteractionContent) for p in msg.content)


def _usage_source(agent: BaseAgent) -> str:
    """The `source` of the agent's model calls in the usage log."""
    return f"agent:{agent.name}"


def _complete(
    agent: BaseAgent,
    request: ChatCompletionRequest,
    *,
    task: str,
    tool_registry: ToolRegistry | None = None,
) -> ChatCompletionResponse:
    """
    A model call of an agent task: tagged with the agent and `task` for the usage log, and counted in the
    agent's usage (`BaseAgent.record_usage`). Every agent task makes its model calls through this.
    """
    response = generate_chat_completion(request, tool_registry=tool_registry, source=_usage_source(agent), task=task)
    agent.record_usage(response.usage)
    return response


class ToolCallTask(BaseAgentTask):
    def __init__(
        self,
        agent: BaseAgent,
        tool_name: str,
        arguments: dict,
        call_id: str | None = None,
    ):
        super().__init__(agent)
        self.tool_name = tool_name
        self.arguments = arguments
        self.call_id = call_id

    def _get_active_tool_filters(self) -> ToolFilterSet | None:
        """Collect argument-level tool filters from all active skills."""
        if not self.agent.active_skills:
            return None
        combined = ToolFilterSet()
        has_any = False
        for skill_name in self.agent.active_skills:
            skill = self.agent.skills.get(skill_name)
            if skill and skill.tool_filters:
                combined.filters.extend(skill.tool_filters.filters)
                has_any = True
        return combined if has_any else None

    def execute(self) -> Generator[ModelMessage, None, ToolCallResult]:
        tool_name = self.tool_name
        arguments = self.arguments
        call_id = self.call_id

        tool = self.agent.tools.get(tool_name)
        if tool is None:
            raise ValueError(f"Tool {tool_name!r} is not registered")

        # enforce argument-level tool filters from active skills
        tool_filter_set = self._get_active_tool_filters()
        if tool_filter_set and not tool_filter_set.allows(tool_name, arguments):
            logger.warning(f"Tool call {tool_name} blocked by tool filters: args={arguments}")
            msg = ModelMessage(
                role="tool",
                content=[
                    ToolCallResultContent(
                        name=tool_name,
                        arguments=arguments,
                        result={
                            "error": f"Tool call '{tool_name}' is not allowed with the given arguments. "
                            f"Active tool filters restrict this operation."
                        },
                        call_id=call_id,
                    )
                ],
            )
            yield msg
            return ToolCallResult("Call blocked", is_error=True)

        # yield a message, requesting approval for the tool call before executing it
        tool_usage_request_message = ModelMessage(
            role="assistant",
            content=[
                UserInteractionContent(
                    interaction_id=call_id,
                    interaction_type="tool_call_request",
                    text=f"Requesting approval to call tool '{tool_name}' with arguments {arguments} and call ID '{call_id}'.",
                    choices=["Allow", "Deny"],
                )
            ],
        )
        yield tool_usage_request_message

        tool_usage_approved = self.agent.request_tool_execution(
            tool_name=tool_name, arguments=arguments, call_id=call_id
        )
        if not tool_usage_approved:
            logger.critical(f"Tool execution for {tool_name} was rejected by the request_tool_execution method.")
            tool_result = {"error": "Tool execution rejected."}
            msg = ModelMessage(
                role="tool",
                content=[
                    ToolCallResultContent(
                        name=tool_name,
                        arguments=arguments,
                        result=tool_result,
                        call_id=call_id,
                    )
                ],
            )
            yield msg
            # self.agent.add_to_history(msg)
            return ToolCallResult("Call rejected", is_error=True)

        try:
            tool_env = dict(self.agent.env)
            # if active_skills:
            #     tool_env["SKILL_NAME"] = ",".join(active_skills)
            #     first_skill = self.agent.skills.get(active_skills[0])
            #     if first_skill:
            #         tool_env["SKILL_DIR"] = first_skill.path
            # tool_result = execute_tool_call(self.agent.tools, tool_name=tool_name, args=arguments)
            # logger.info(f"Tool invocation {tool_name} args={arguments} with cwd={self.agent.cwd}")
            tool_result = invoke_tool(
                tool,
                args=arguments,
                env=tool_env,
                cwd=self.agent.cwd,
                caller_id=f"agent:{self.agent.name}:{call_id}",
                secret_keys=self.agent.secret_keys,
            )
            # logger.debug(f"Tool {tool_name} returned result: {tool_result}")

            if isinstance(tool, McpTool):
                # todo check if the tool is an mcp app from its meta data and server capabilities
                # todo load the ui resource
                pass

        except Exception as e:
            logger.exception(f"Error executing tool {tool_name}", exc_info=e)
            tool_result = ToolCallResult(text=str(e), structured_content={"error": str(e)}, is_error=True)

        msg = ModelMessage(
            role="tool",
            content=[
                ToolCallResultContent(
                    name=tool_name,
                    arguments=arguments,
                    result=tool_result.structured_content or tool_result.text,
                    call_id=call_id,
                )
            ],
        )
        yield msg
        # self.agent.add_to_history(msg)
        return tool_result


class LLMTask(BaseAgentTask):
    """Generate LLM chat completion response in the current context. Handles tool calls"""

    MAX_TOOL_CALLS = 10  # to prevent infinite loops of tool calls
    #MAX_MESSAGE_HISTORY = 30  # hard history item count cap
    MAX_RECURSION = 10

    def __init__(
        self,
        agent: BaseAgent,
        message: str | list[ContentPart],
        allowed_tools: set[str] | None = None,
        output_format: str | None = None,
        output_schema: str | None = None,
    ):
        super().__init__(agent)
        self.message = message
        self.allowed_tools = allowed_tools
        if self.allowed_tools is None:
            self.allowed_tools = set(self.agent.allowed_tools)
        self.output_format = output_format
        self.output_schema = output_schema

    def _compute_effective_tools(self) -> set[str]:
        base_tools = set(self.agent.allowed_tools)
        if not self.agent.active_skills:
            return base_tools

        skill_tools = set()
        all_skills_unrestricted = True
        for skill_name in self.agent.active_skills:
            skill = self.agent.skills.get(skill_name)
            if skill and skill.tool_filters:
                all_skills_unrestricted = False
                skill_tools.update(skill.tool_filters.tool_names())
            elif skill and skill.allowed_tools:
                all_skills_unrestricted = False
                skill_tools.update(t.lower() for t in skill.allowed_tools)

        if all_skills_unrestricted:
            return base_tools

        effective = {t for t in base_tools if t.lower() in skill_tools}
        if not effective:
            logger.warning(
                "Skill allowed_tools intersection with agent tools is empty — no tools available for this request."
            )
        return effective

    def _calculate_max_tokens(self, system_prompt: str, messages: list[ContentPart]) -> int:
        """Calculate the maximum number of tokens needed to complete the response"""
        str_len = len(system_prompt)
        for message in messages:
            str_len += len(message.to_text())
        # simple heuristic: 1 token ~ 4 characters
        max_tokens = str_len // 4
        return int(max_tokens + 8 * 1024)

    def execute(self) -> Iterator[ModelMessage]:
        full_system_prompt = self._build_system_prompt()
        prompt = message_to_prompt(self.message) or ""
        allowed_tools = self.allowed_tools  # if self.allowed_tools else self._compute_effective_tools()
        # message history (last MAX_MESSAGE_HISTORY messages)
        #input_messages = list(self.agent.message_history[-self.MAX_MESSAGE_HISTORY :])
        input_messages = self.agent.message_history

        request = ChatCompletionRequest(
            prompt=prompt,
            temperature=0.0,
            model=self.agent.model,
            model_parameters=self.agent.model_parameters,
            system=full_system_prompt,
            messages=input_messages,
            tools=allowed_tools,
            context_id=self.agent.context_id,
            output_format=self.output_format,
            output_schema=self.output_schema,
            max_tokens=self._calculate_max_tokens(full_system_prompt, input_messages),
        )
        # add user request to message history *before* the completion so ordering is correct
        if prompt and len(prompt.strip()) > 0:
            user_message = ModelMessage(role="user", content=[TextContent(text=prompt)])
            self.agent.add_to_history(user_message)
            # input_messages.append(user_message)

        response = self._request_completion(request)
        logger.info(f"Received model response with {len(response.output)} content parts.")

        # yield all message from parse_response
        for msg in self._handle_response_with_tool_calls(prompt, request, response):
            yield msg
            # approval requests are for the human, not part of the model conversation
            if not _is_interaction_message(msg):
                self.agent.add_to_history(msg)

    def _handle_response_with_tool_calls(
        self, prompt, request: ChatCompletionRequest, response, i=0
    ) -> Iterator[ModelMessage]:

        # print("_handle_response_with_tool_calls", response.output)

        # recursion breaker
        if i >= self.MAX_RECURSION:
            logger.warning("Too many tool call recursion detected.")
            bot_message = ModelMessage(role="assistant", content=response.output, usage=response.usage)
            yield bot_message
            return

        # handle tools calls
        tools_called = 0
        tool_call_failed = False
        while True:
            tool_call_contents = [content for content in response.output if isinstance(content, ToolCallContent)]
            if len(tool_call_contents) < 1:
                if tools_called == 0:
                    logger.debug(
                        "No tool calls detected in the model response. Proceeding to yield the final response."
                    )

                bot_message = ModelMessage(role="assistant", content=response.output, usage=response.usage)
                yield bot_message
                break  # no tool calls, we can proceed without re-generating the response.

            logger.debug(f"Detected {len(tool_call_contents)} tool calls in the model response.")

            if tools_called >= self.MAX_TOOL_CALLS:
                logger.error(
                    "Too many tool calls detected in the response. Stopping further processing to avoid infinite loops."
                )
                yield ModelMessage(
                    role="assistant",
                    content=[
                        TextContent(
                            text="Error: Too many tool calls detected in the response. Stopping further processing."
                        )
                    ],
                )
                break

            # execute *all* tool calls in the response (the model may return several parallel
            # tool calls in a single response) before re-generating based on their results.
            tool_call_failed = False
            for n, tool_call in enumerate(tool_call_contents):
                logger.debug(f"Next tool call to process: {tool_call.name} and call ID {tool_call.call_id}")
                # stream the tool call; execute() adds it to the history when the consumer resumes, i.e. before the
                # tool runs, so the tool result follows its call in the history.
                # (the response's usage goes on its first message only, so it is counted once)
                yield ModelMessage(
                    role="assistant",
                    content=[tool_call],
                    usage=response.usage if n == 0 else None,
                )

                tool_task = ToolCallTask(
                    agent=self.agent,
                    tool_name=tool_call.name,
                    arguments=tool_call.arguments,
                    call_id=tool_call.call_id,
                )
                tool_result = None
                try:
                    for msg in tool_task.execute():
                        if isinstance(msg, ModelMessage) and isinstance(msg.content[0], ToolCallResultContent):
                            tool_result = msg.content[0].result
                            # add the tool result to the message history so that it can be used as context for the next response generation
                            # self.agent.add_to_history(msg)
                            yield msg
                        else:
                            # if the tool task yields any other messages (e.g. user interaction requests), we yield them immediately
                            # todo: add to message history as well?
                            if isinstance(msg, ModelMessage):
                                # approval requests only go out if the human answers through this stream
                                if not isinstance(msg.content[0], UserInteractionContent) or self.agent.hitl.interactive:
                                    yield msg
                except Exception as e:
                    logger.error("Exception while processing tool call.", exc_info=True)

                tools_called += 1
                if tool_result is None:
                    logger.error(
                        f"Tool call {tool_call.name} did not return a valid result."
                    )
                    yield ModelMessage(
                        role="assistant",
                        content=[TextContent(text=f"Tool '{tool_call.name}' did not return a valid result.")],
                    )
                    tool_call_failed = True
                    break  # if a tool call did not return a valid result, we stop executing tool calls

            if tool_call_failed: # if a tool call failed we exit here
                break
            # every tool call of this response has been executed: leave the loop, the response is
            # re-generated below (looping again would re-run the same tool calls of the same response)
            break
        # main loop end

        if tools_called > 0 and not tool_call_failed:
            logger.info(f"{tools_called} tool calls were made in the response.")
            # now that every tool call has been executed, re-generate the response based on the
            # original prompt and the updated message history that includes all tool results
            # request.prompt = ("Original prompt: " + request.prompt
            #                  + "Based on the tool call results proceed with the request.")
            # snapshot of the updated message history
            # todo dynamically adjust the history window or use compaction
            #request.messages = list(self.agent.message_history[-self.MAX_MESSAGE_HISTORY :])
            request.messages = list(self.agent.message_history)  # a snapshot: the history grows while the response is handled
            request.prompt = ""  # already in history; re-sending it after the tool result makes the model ask again
            response2 = self._request_completion(request)
            logger.info(
                f"Received model response after {tools_called} tool calls with {len(response2.output)} content parts."
            )

            # recursively handle response with tool calls
            for msg in self._handle_response_with_tool_calls(prompt, request, response2, i + 1):
                yield msg

            #yield LLMTask(agent=self.agent)


    def _request_completion(self, request):
        # print("_request_completions", request.messages)
        return _complete(self.agent, request, task="llm", tool_registry=self.agent.tools)

    def _build_system_prompt(self) -> list[str]:
        """
        Build the full system prompt for the agent, including the base system prompt and any additional information from loaded skills.
        """
        # current_datetime = datetime.now().isoformat()
        # agent_context_info = "\n".join(
        #     [
        #         "CONTEXT INFORMATION:",
        #         f"Current conversation context ID: {self.agent.context_id}",
        #         f"Current date and time: {current_datetime}",
        #     ]
        # )

        system_prompts = [self.agent.system_prompt, self.agent.developer_prompt]
        skills_prompts = self._build_skills_prompt()
        system_prompts.extend(skills_prompts)
        return system_prompts

    def _build_skills_prompt(self) -> list[str]:
        """
        Returns a combined prompt for all loaded skills that can be included in the system prompt
        to provide the agent with information about its skills and how to use them.
        :return:
        """
        skills_prompts = []
        if not self.agent.active_skills:
            return skills_prompts
        for skill_name in self.agent.active_skills:
            skill = self.agent.skills.get(skill_name)
            if skill:
                skills_prompt = f"## Skill: {skill_name}\n"
                skills_prompt += f"{skill.description}\n\n"
                skills_prompt += f"Instructions:\n{skill.instructions}\n"
                skills_prompts.append(skills_prompt)
        return skills_prompts

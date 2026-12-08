

# class FinalizeTask(BaseAgentTask):
#     def __init__(self, agent: "BaseAgent"):
#         super().__init__(agent)
#
#     def execute(self) -> Iterator[ModelMessage | BaseTask]:
#         #yield ModelMessage(role="assistant",
#         #                   content=[TextContent(text=f"Finalizing response after processing tool results.")])
#         yield LLMTask(self.agent, message="Based on the tool results, continue processing the original prompt and provide the next response.",
#                       allowed_tools=set())



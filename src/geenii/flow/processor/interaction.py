from typing import Any, Literal

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor
from geenii.flow.interaction import Interaction, InteractionKind


class InteractionConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(populate_by_name=True)

    kind: InteractionKind = "approve"
    prompt: str
    choices: list[str] | None = None
    input_schema: dict | None = pydantic.Field(None, alias="schema", description='JSON schema for "input"/"form"')
    default: Any = None
    timeout: float | None = None
    secret: bool = False
    key: str = pydantic.Field("answer", description='Interaction id within the step ("<step_id>:<key>")')
    on_reject: Literal["fail", "false"] = pydantic.Field(
        "fail", description='"approve" answered no: fail the step, or output false'
    )


@register_processor("interaction")
class InteractionProcessor(FlowProcessor):
    """
    Asks the user (a breakpoint): approve, choose, enter a value or fill a form.
    The output is the answer. Without a live responder, the run waits until the interaction is answered.
    """

    config_model = InteractionConfig
    title = "Ask the user"
    category = "control"
    icon = "message-circle-question"

    def process(self, input_data: Any, ctx: FlowContext) -> Any:
        c: InteractionConfig = self.config
        answer = ctx.interact(
            Interaction(
                id=c.key,
                kind=c.kind,
                prompt=c.prompt,
                choices=c.choices,
                input_schema=c.input_schema,
                default=c.default,
                timeout=c.timeout,
                secret=c.secret,
            )
        )
        if c.kind == "approve" and not answer and c.on_reject == "fail":
            raise RuntimeError("Rejected")
        return answer

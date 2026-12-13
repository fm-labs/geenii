from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor


class FailConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    message: str = pydantic.Field("Failed", description="The error message (${...} references work)")


class FlowFailure(RuntimeError):
    """Raised by the fail processor"""


@register_processor("fail")
class FailProcessor(FlowProcessor):
    """
    Fails the step with a message. Give the step a `when:` condition to fail only then, e.g.
    `when: ${check.data.count} == 0`; with on_error: stop (the default) the run stops.
    """

    config_model = FailConfig
    title = "Fail"
    category = "control"
    icon = "octagon-x"

    def process(self, input_data: Any, ctx: FlowContext) -> Any:
        raise FlowFailure(self.config.message)

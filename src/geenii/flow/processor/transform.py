from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor


class TransformConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    value: Any = pydantic.Field(None, description="The output, with ${...} references resolved (any structure)")


@register_processor("transform")
class TransformProcessor(FlowProcessor):
    """Reshapes data without a script: the output is `value` with its ${...} references resolved."""

    config_model = TransformConfig
    title = "Transform"
    category = "data"
    icon = "shuffle"

    def process(self, input_data: Any, ctx: FlowContext) -> Any:
        return self.config.value

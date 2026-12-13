from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor


class ServiceCallConfig(pydantic.BaseModel):
    service: str = pydantic.Field(..., description="Service id (from the flow's services or the shared definitions)")
    method: str = pydantic.Field(..., description="A callable method of the service")
    args: dict[str, Any] = {}


@register_processor("service_call")
class ServiceCallProcessor(FlowProcessor):
    """Calls a method of a service (only methods the service marks as callable). The output is the method's result."""

    config_model = ServiceCallConfig
    title = "Call a service"
    category = "services"
    icon = "plug"

    def process(self, input_data: Any, ctx: FlowContext):
        c: ServiceCallConfig = self.config
        service = ctx.service(c.service)
        yield StepEvent("log", f"{c.service}.{c.method}()")
        return service.call(c.method, c.args)

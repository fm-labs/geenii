import inspect
from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor
from geenii.flow.service.base import current_step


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
        token = current_step.set(ctx)
        try:
            result = service.call(c.method, c.args, stream=True)
            if inspect.isgenerator(result):
                # a streaming method: its events (e.g. output lines) become the step's events
                result = yield from result
            return result
        finally:
            try:
                current_step.reset(token)
            except ValueError:
                pass  # closed from another context (e.g. a cancelled run)

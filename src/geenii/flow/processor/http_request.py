from collections.abc import Generator
from typing import Any, ClassVar

import httpx
import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor


class HttpRequestConfig(pydantic.BaseModel):
    url: str
    method: str = "GET"
    headers: dict[str, str] = {}
    params: dict[str, Any] = {}
    body: Any = pydantic.Field(None, description="Sent as JSON")
    form: dict[str, Any] | None = pydantic.Field(None, description="Sent form-encoded")
    content: str | None = pydantic.Field(None, description="Sent as is (set a Content-Type header)")
    timeout: float = 30.0
    raise_for_status: bool = True

    @pydantic.model_validator(mode="after")
    def _one_body(self) -> "HttpRequestConfig":
        if sum(x is not None for x in (self.body, self.form, self.content)) > 1:
            raise ValueError("Set only one of body, form and content")
        return self


class HttpRequestOutput(pydantic.BaseModel):
    status: int
    headers: dict[str, str]
    text: str
    data: Any = None


@register_processor("http_request", aliases=["read_http"])
class HttpRequestProcessor(FlowProcessor):
    """Sends an HTTP request. `body` is sent as JSON, `form` form-encoded, `content` as is; a JSON response is parsed into `data`."""

    config_model = HttpRequestConfig
    output_model = HttpRequestOutput
    title = "HTTP request"
    category = "network"
    icon = "globe"

    # override in tests, e.g. with httpx.MockTransport
    transport: ClassVar[httpx.BaseTransport | None] = None

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, HttpRequestOutput]:
        c: HttpRequestConfig = self.config
        yield StepEvent("log", f"{c.method} {c.url}")
        with httpx.Client(timeout=c.timeout, transport=self.transport) as client:
            resp = client.request(
                c.method,
                c.url,
                headers=c.headers,
                params=c.params,
                json=c.body,
                data=c.form,
                content=c.content,
            )
        if c.raise_for_status:
            resp.raise_for_status()
        data = None
        if "json" in resp.headers.get("content-type", ""):
            data = resp.json()
        return HttpRequestOutput(
            status=resp.status_code,
            headers=dict(resp.headers),
            text=resp.text,
            data=data,
        )

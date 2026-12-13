import json
from typing import Any, ClassVar, Literal

import httpx
import pydantic

from geenii.flow.service.base import FlowService, register_service, service_method


class WebhookServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    url: str = pydantic.Field(..., description="The webhook URL; use ${secrets.NAME}, it is a credential")
    format: Literal["slack", "discord", "teams", "json"] = pydantic.Field(
        "json", description="How send() builds the message"
    )
    headers: dict[str, str] = {}
    timeout: float = 30.0


def _with_data(text: str, data: Any, fence: str = "```") -> str:
    if data is None:
        return text
    body = json.dumps(data, indent=2, ensure_ascii=False, default=str)
    return f"{text}\n{fence}json\n{body}\n{fence}" if text else f"{fence}json\n{body}\n{fence}"


def build_payload(fmt: str, text: str, title: str | None = None, data: Any = None) -> dict:
    if fmt == "slack":
        return {"text": _with_data(f"*{title}*\n{text}" if title else text, data)}
    if fmt == "discord":
        content = _with_data(f"**{title}**\n{text}" if title else text, data)
        return {"content": content[:2000]}  # Discord's limit
    if fmt == "teams":
        return {
            "@type": "MessageCard",
            "@context": "https://schema.org/extensions",
            "summary": title or text[:80],
            "title": title,
            "text": _with_data(text, data),
        }
    return {"title": title, "text": text, "data": data}


@register_service("webhook")
class WebhookService(FlowService):
    """
    An outgoing webhook: posts messages to Slack, Discord or Teams incoming webhooks,
    or JSON to any endpoint.
    """

    config_model = WebhookServiceConfig
    title = "Outgoing webhook"
    category = "communication"
    icon = "send"

    # override in tests, e.g. with httpx.MockTransport
    transport: ClassVar[httpx.BaseTransport | None] = None

    def open(self):
        c: WebhookServiceConfig = self.config
        self.client = httpx.Client(headers=c.headers, timeout=c.timeout, transport=self.transport)

    def close(self):
        client = getattr(self, "client", None)
        if client is not None:
            client.close()

    def values(self) -> dict:
        return {"format": self.config.format}  # not the URL: it carries the credential

    def _post(self, payload: Any) -> dict:
        resp = self.client.post(self.config.url, json=payload)
        if resp.is_error:
            raise RuntimeError(f"Webhook returned HTTP {resp.status_code}: {resp.text[:500]}")
        return {"status": resp.status_code, "text": resp.text}

    @service_method
    def send(self, text: str, title: str | None = None, data: Any = None) -> dict:
        """Post a message (built for the configured format); `data` is added as a JSON block"""
        return self._post(build_payload(self.config.format, text, title, data))

    @service_method
    def post(self, json: Any) -> dict:
        """Post any JSON as is"""
        return self._post(json)

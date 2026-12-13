from typing import Any, ClassVar

import httpx
import pydantic

from geenii.flow.service.base import FlowService, register_service, service_method


class HttpServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    base_url: str = pydantic.Field(..., description="Requests are relative to this URL")
    headers: dict[str, str] = {}
    bearer_token: str | None = pydantic.Field(None, description="Sent as 'Authorization: Bearer <token>'")
    username: str | None = pydantic.Field(None, description="Basic auth user")
    password: str | None = pydantic.Field(None, description="Basic auth password")
    timeout: float = 30.0
    verify: bool = True


def response_dict(resp: httpx.Response) -> dict:
    data = None
    if "json" in resp.headers.get("content-type", ""):
        try:
            data = resp.json()
        except ValueError:
            data = None
    return {"status": resp.status_code, "headers": dict(resp.headers), "text": resp.text, "data": data}


@register_service("http")
class HttpService(FlowService):
    """An HTTP API: a base URL with auth headers, shared by the steps that call it"""

    config_model = HttpServiceConfig
    title = "HTTP API"
    category = "network"
    icon = "globe"

    # override in tests, e.g. with httpx.MockTransport
    transport: ClassVar[httpx.BaseTransport | None] = None

    def open(self):
        c: HttpServiceConfig = self.config
        headers = dict(c.headers)
        if c.bearer_token:
            headers["Authorization"] = f"Bearer {c.bearer_token}"
        auth = (c.username, c.password or "") if c.username else None
        self.client = httpx.Client(
            base_url=c.base_url,
            headers=headers,
            auth=auth,
            timeout=c.timeout,
            verify=c.verify,
            transport=self.transport,
        )

    def close(self):
        client = getattr(self, "client", None)
        if client is not None:
            client.close()

    def values(self) -> dict:
        return {"base_url": self.config.base_url}

    @service_method
    def request(
        self,
        method: str = "GET",
        path: str = "",
        params: dict | None = None,
        json: Any = None,
        data: dict | None = None,
        headers: dict | None = None,
        raise_for_status: bool = True,
    ) -> dict:
        """Send a request relative to the base URL. Returns status, headers, text and parsed JSON data."""
        resp = self.client.request(method, path, params=params, json=json, data=data, headers=headers)
        if raise_for_status:
            resp.raise_for_status()
        return response_dict(resp)

    @service_method
    def get(self, path: str = "", params: dict | None = None) -> dict:
        """GET a path relative to the base URL"""
        return self.request("GET", path, params=params)

    @service_method
    def post(self, path: str = "", json: Any = None) -> dict:
        """POST JSON to a path relative to the base URL"""
        return self.request("POST", path, json=json)

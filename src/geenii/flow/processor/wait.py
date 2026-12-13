import time
from collections.abc import Generator
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pydantic

from geenii.flow.duration import to_seconds
from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor

Duration = str | float


class WaitConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    duration: Duration | None = pydantic.Field(None, description="Just wait this long, e.g. 30s, 5m")
    file: str | None = pydantic.Field(None, description="Or: wait until this file exists")
    file_exists: bool = pydantic.Field(True, description="file: false waits until it is gone")
    url: str | None = pydantic.Field(None, description="Or: wait until a GET of this URL answers with `status`")
    status: list[int] | None = pydantic.Field(None, description="url: the accepted status codes (default: any 2xx)")
    interval: Duration = pydantic.Field("2s", description="Time between checks")
    timeout: Duration = pydantic.Field("5m", description="Fail after this long")

    @pydantic.model_validator(mode="after")
    def _one_kind(self):
        kinds = [k for k in ("duration", "file", "url") if getattr(self, k) is not None]
        if len(kinds) != 1:
            raise ValueError("set exactly one of duration, file, url")
        for name in ("duration", "interval", "timeout"):
            seconds = to_seconds(getattr(self, name))
            if seconds is not None and seconds < 0:
                raise ValueError(f"{name} must not be negative")
        if to_seconds(self.interval) <= 0:
            raise ValueError("interval must be more than 0")
        return self


class WaitOutput(pydantic.BaseModel):
    waited: float
    checks: int
    status: int | None = None


@register_processor("wait")
class WaitProcessor(FlowProcessor):
    """
    Waits: for a while, until a file appears (or disappears), or until a URL answers,
    e.g. until a deployed service is healthy. Fails when the timeout passes.
    """

    config_model = WaitConfig
    output_model = WaitOutput
    title = "Wait"
    category = "control"
    icon = "hourglass"

    # override in tests, e.g. with httpx.MockTransport
    transport: ClassVar[httpx.BaseTransport | None] = None

    @staticmethod
    def _sleep(seconds: float, ctx: FlowContext):
        """Sleep in short slices, so a cancelled run or step stops waiting"""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if getattr(ctx, "stopping", False):
                raise RuntimeError("Stopped while waiting")
            time.sleep(min(left, 0.2))

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, WaitOutput]:
        c: WaitConfig = self.config
        start = time.monotonic()
        if c.duration is not None:
            seconds = to_seconds(c.duration)
            yield StepEvent("log", f"Waiting {seconds:g}s")
            self._sleep(seconds, ctx)
            return WaitOutput(waited=round(time.monotonic() - start, 3), checks=0)

        interval, timeout = to_seconds(c.interval), to_seconds(c.timeout)
        client = httpx.Client(timeout=min(interval * 5, 30), transport=self.transport) if c.url else None
        what = c.url or f"{c.file} to {'exist' if c.file_exists else 'be removed'}"
        yield StepEvent("log", f"Waiting for {what} (every {interval:g}s, at most {timeout:g}s)")
        checks, last = 0, None
        try:
            while True:
                checks += 1
                if client is not None:
                    try:
                        resp = client.get(c.url)
                        last = resp.status_code
                        ok = resp.status_code in c.status if c.status else resp.is_success
                    except httpx.HTTPError as e:
                        last, ok = None, False
                        yield StepEvent("log", f"Check {checks}: {type(e).__name__}")
                else:
                    ok = Path(c.file).expanduser().exists() == c.file_exists
                if ok:
                    return WaitOutput(waited=round(time.monotonic() - start, 3), checks=checks, status=last)
                if time.monotonic() - start + interval > timeout:
                    detail = f" (last status {last})" if last is not None else ""
                    raise TimeoutError(f"Gave up waiting for {what} after {timeout:g}s{detail}")
                self._sleep(interval, ctx)
        finally:
            if client is not None:
                client.close()

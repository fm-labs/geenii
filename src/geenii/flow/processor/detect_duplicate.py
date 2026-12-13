import hashlib
import json
from collections.abc import Generator
from typing import Any

import jmespath
import pydantic
from jmespath.exceptions import JMESPathError

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor
from geenii.flow.duration import to_seconds
from geenii.flow.service.state import StateService


class DetectDuplicateConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    items: Any = pydantic.Field(None, description="A list (or one item); default: the step input")
    key: str | None = pydantic.Field(
        None, description='JMESPath giving what identifies an item, e.g. "id" or "[path, modified]"; default: all of it'
    )
    service: str | None = pydantic.Field(None, description="A state service; default: the flow's own state")
    cache_id: str | None = pydantic.Field(None, description="Separates the seen keys of steps; default: the step id")
    ttl: str | None = pydantic.Field(None, description="Forget seen items after this long, e.g. 30d")
    remember: bool = pydantic.Field(True, description="Record the new items as seen (false: only check)")

    @pydantic.field_validator("key")
    @classmethod
    def _compiles(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                jmespath.compile(v)
            except JMESPathError as e:
                raise ValueError(f"invalid JMESPath expression: {e}") from None
        return v

    @pydantic.field_validator("ttl")
    @classmethod
    def _ttl(cls, v: str | None) -> str | None:
        to_seconds(v)
        return v


class DetectDuplicateOutput(pydantic.BaseModel):
    new: list[Any]
    duplicates: list[Any]
    new_count: int
    duplicate_count: int


def item_key(item: Any, key: str | None) -> str:
    value = item if key is None else jmespath.search(key, item)
    text = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


@register_processor("detect_duplicate")
class DetectDuplicateProcessor(FlowProcessor):
    """
    Splits items into new ones and ones already seen, in this run or earlier runs.
    Seen keys are kept in a state service, so cron and watch flows handle each item once.
    """

    config_model = DetectDuplicateConfig
    output_model = DetectDuplicateOutput
    title = "Detect duplicates"
    category = "data"
    icon = "copy-check"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, DetectDuplicateOutput]:
        c: DetectDuplicateConfig = self.config
        items = input_data if c.items is None else c.items
        if items is None:
            items = []
        elif not isinstance(items, list):
            items = [items]
        owned = c.service is None
        state = StateService({}, ctx=ctx, service_id="state") if owned else ctx.service(c.service, StateService)
        if owned:
            state.open()
        prefix = f"dedup:{c.cache_id or getattr(ctx, 'step_id', None) or 'default'}:"
        new, duplicates = [], []
        batch: set[str] = set()  # duplicates within these items
        try:
            for item in items:
                key = prefix + item_key(item, c.key)
                if key in batch:
                    is_new = False
                elif c.remember:
                    is_new = state.put_if_absent(key, True, c.ttl)
                else:
                    is_new = state.get(key) is None
                batch.add(key)
                (new if is_new else duplicates).append(item)
        finally:
            if owned:
                state.close()
        yield StepEvent("log", f"{len(new)} new, {len(duplicates)} already seen")
        return DetectDuplicateOutput(
            new=new, duplicates=duplicates, new_count=len(new), duplicate_count=len(duplicates)
        )

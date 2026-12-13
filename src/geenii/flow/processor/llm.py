import json
import time
from typing import Any

import jsonschema
import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor


class LlmMessage(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    role: str = pydantic.Field(..., description='"user", "assistant" or "system"')
    content: str


class LlmConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    model: str | None = pydantic.Field(None, description='Model id ("provider:model"); default: the default model')
    system: str | list[str] | None = pydantic.Field(None, description="System prompt(s)")
    prompt: str | None = pydantic.Field(None, description="The prompt; default: the step input as text")
    messages: list[LlmMessage] = pydantic.Field([], description="Earlier messages of the conversation")
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = pydantic.Field(None, gt=0)
    json_schema: dict | None = pydantic.Field(None, description="Ask for JSON matching this schema; parsed into data")


class LlmOutput(pydantic.BaseModel):
    text: str = ""
    data: Any = None
    model: str | None = None
    usage: dict | None = None


def input_as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str, indent=2)


@register_processor("llm")
class LlmProcessor(FlowProcessor):
    """
    One completion of a language model; with json_schema the answer is parsed into `data`.

    The prompt (templated with ${...}) can come with a system prompt and earlier messages. With
    json_schema the answer is JSON, parsed and checked against the schema.
    Token usage is recorded in the usage stats (source "flow:<flow name>").
    """

    config_model = LlmConfig
    output_model = LlmOutput
    title = "Language model"
    category = "ai"
    icon = "sparkles"

    def process(self, input_data: Any, ctx: FlowContext):
        from geenii.ai import generate_chat_completion
        from geenii.chat_models import JsonContent, TextContent
        from geenii.config import DEFAULT_COMPLETION_MODEL
        from geenii.datamodels import ChatCompletionRequest, ModelMessage

        c: LlmConfig = self.config
        prompt = c.prompt if c.prompt is not None else input_as_text(input_data)
        if not prompt.strip():
            raise ValueError("The prompt is empty (set `prompt` or pass an input)")
        system = [c.system] if isinstance(c.system, str) else c.system
        request = ChatCompletionRequest(
            model=c.model or DEFAULT_COMPLETION_MODEL,
            prompt=prompt,
            system=system,
            messages=[ModelMessage(role=m.role, content=[TextContent(text=m.content)]) for m in c.messages],
            temperature=c.temperature,
            top_p=c.top_p,
            max_tokens=c.max_tokens,
            output_format="json" if c.json_schema else None,
            output_schema=c.json_schema,
            context_id=f"{ctx.id}-{ctx.key}",
        )
        yield StepEvent("log", f"Asking {request.model}")
        started = time.monotonic()
        response = generate_chat_completion(request, source=f"flow:{ctx.flow_name}", task="flow.llm")
        usage = response.usage.model_dump(exclude_none=True) if response.usage else None
        ctx.emit(
            "llm", {"model": response.model or request.model, "usage": usage, "duration": time.monotonic() - started}
        )

        parts = response.output or []
        text = response.output_text or "\n".join(p.text for p in parts if isinstance(p, TextContent)).strip()
        data = next((p.data for p in parts if isinstance(p, JsonContent)), None)
        if c.json_schema:
            if data is None:
                try:
                    data = json.loads(_strip_fences(text))
                except json.JSONDecodeError as e:
                    raise ValueError(f"The model's answer is not JSON: {e}") from None
            try:
                jsonschema.validate(data, c.json_schema)
            except jsonschema.ValidationError as e:
                raise ValueError(f"The model's answer doesn't match json_schema: {e.message}") from None
        return LlmOutput(text=text, data=data, model=response.model or request.model, usage=usage)


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()

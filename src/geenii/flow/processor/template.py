from pathlib import Path
from typing import Any

import jinja2
import pydantic
from jinja2.sandbox import SandboxedEnvironment

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor


class TemplateConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    template: str | None = pydantic.Field(None, description="The Jinja template text")
    template_file: str | None = pydantic.Field(None, description="Or: a file with the template")
    values: dict[str, Any] = pydantic.Field({}, description="Names the template can use (besides input and vars)")
    strict: bool = pydantic.Field(True, description="Undefined names are errors (false: they render empty)")
    encoding: str = "utf-8"

    @pydantic.model_validator(mode="after")
    def _one_source(self):
        if (self.template is None) == (self.template_file is None):
            raise ValueError("set either template or template_file")
        return self


class TemplateOutput(pydantic.BaseModel):
    text: str


@register_processor("template")
class TemplateProcessor(FlowProcessor):
    """
    Renders a Jinja template (https://jinja.palletsprojects.com) in a sandbox. The template sees
    `values`, `input` (the step input) and `vars` (the flow variables).
    """

    config_model = TemplateConfig
    output_model = TemplateOutput
    title = "Render template"
    category = "data"
    icon = "file-code"

    def process(self, input_data: Any, ctx: FlowContext) -> TemplateOutput:
        c: TemplateConfig = self.config
        if c.template_file is not None:
            source = Path(c.template_file).expanduser().read_text(encoding=c.encoding)
        else:
            source = c.template
        env = SandboxedEnvironment(
            undefined=jinja2.StrictUndefined if c.strict else jinja2.Undefined,
            keep_trailing_newline=True,
            trim_blocks=True,
            lstrip_blocks=True,
            autoescape=False,
        )
        names = {"input": input_data, "vars": dict(getattr(ctx, "vars", None) or {}), **c.values}
        try:
            return TemplateOutput(text=env.from_string(source).render(names))
        except jinja2.TemplateError as e:
            line = f" (line {e.lineno})" if getattr(e, "lineno", None) else ""
            raise ValueError(f"Template error{line}: {e}") from None

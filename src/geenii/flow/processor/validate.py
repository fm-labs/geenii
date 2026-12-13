import json
from pathlib import Path
from typing import Any

import jsonschema
import pydantic
import yaml
from jsonschema.validators import validator_for

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor


class ValidateConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    data: Any = pydantic.Field(None, description="The data to check; default: the step input")
    json_schema: dict[str, Any] | None = pydantic.Field(None, alias="schema", description="A JSON Schema")
    schema_file: str | None = pydantic.Field(None, description="Or: a JSON or YAML file with the schema")
    fail: bool = pydantic.Field(True, description="Fail the step if the data is invalid (false: report in the output)")
    max_errors: int = pydantic.Field(20, ge=1, description="Report at most this many errors")

    @pydantic.model_validator(mode="after")
    def _one_schema(self):
        if (self.json_schema is None) == (self.schema_file is None):
            raise ValueError("set either schema or schema_file")
        if self.json_schema is not None:
            try:
                validator_for(self.json_schema).check_schema(self.json_schema)
            except jsonschema.SchemaError as e:
                raise ValueError(f"invalid JSON Schema: {e.message}") from None
        return self


class ValidationIssue(pydantic.BaseModel):
    path: str
    message: str


class ValidateOutput(pydantic.BaseModel):
    valid: bool
    errors: list[ValidationIssue]
    data: Any = None


def _json_path(parts) -> str:
    path = "$"
    for p in parts:
        path += f"[{p}]" if isinstance(p, int) else f".{p}"
    return path


@register_processor("validate")
class ValidateProcessor(FlowProcessor):
    """
    Checks data against a JSON Schema. Fails with the errors, or (fail: false) reports them in
    the output; the data is passed on in either case.
    """

    config_model = ValidateConfig
    output_model = ValidateOutput
    title = "Validate data"
    category = "data"
    icon = "shield-check"

    def process(self, input_data: Any, ctx: FlowContext) -> ValidateOutput:
        c: ValidateConfig = self.config
        data = input_data if c.data is None else c.data
        schema = c.json_schema
        if schema is None:
            path = Path(c.schema_file).expanduser()
            text = path.read_text()
            schema = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
        validator_cls = validator_for(schema)
        validator_cls.check_schema(schema)
        found = sorted(validator_cls(schema).iter_errors(data), key=lambda e: list(map(str, e.absolute_path)))
        errors = [ValidationIssue(path=_json_path(e.absolute_path), message=e.message) for e in found[: c.max_errors]]
        if errors and c.fail:
            more = f" (and {len(found) - len(errors)} more)" if len(found) > len(errors) else ""
            lines = "; ".join(f"{e.path}: {e.message}" for e in errors[:5])
            raise ValueError(f"{len(found)} validation error(s){more}: {lines}")
        return ValidateOutput(valid=not found, errors=errors, data=data)

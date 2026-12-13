from typing import Any

import jmespath
import pydantic
from jmespath.exceptions import JMESPathError

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor


class QueryConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    data: Any = pydantic.Field(None, description="The data to query; default: the step input")
    expression: str | dict[str, str] = pydantic.Field(
        ...,
        description="A JMESPath expression, e.g. \"items[?state=='open'].name\"; "
        "or several by name (the output is an object with these keys)",
    )

    @pydantic.field_validator("expression")
    @classmethod
    def _compiles(cls, v: str | dict[str, str]) -> str | dict[str, str]:
        for name, expr in ({"expression": v} if isinstance(v, str) else v).items():
            try:
                jmespath.compile(expr)
            except JMESPathError as e:
                raise ValueError(f"invalid JMESPath expression ({name}): {e}") from None
        return v


@register_processor("query")
class QueryProcessor(FlowProcessor):
    """
    Selects, filters and reshapes data with JMESPath (https://jmespath.org).
    The output is the result, or an object of results when `expression` names several.
    """

    config_model = QueryConfig
    title = "Query data"
    category = "data"
    icon = "filter"

    def process(self, input_data: Any, ctx: FlowContext) -> Any:
        c: QueryConfig = self.config
        data = input_data if c.data is None else c.data
        if isinstance(c.expression, str):
            return jmespath.search(c.expression, data)
        return {name: jmespath.search(expr, data) for name, expr in c.expression.items()}

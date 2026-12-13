import csv
import io
import json
import tomllib
from typing import Any, Literal

import pydantic
import tomli_w
import yaml

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor

TextFormat = Literal["json", "yaml", "toml", "csv", "tsv", "lines"]


class ConvertConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", populate_by_name=True)

    content: Any = pydantic.Field(None, description="Text to parse, or data to write; default: the step input")
    from_format: Literal["auto", "data", "json", "yaml", "toml", "csv", "tsv", "lines"] = pydantic.Field(
        "auto",
        alias="from",
        description='"auto": a string is parsed as JSON, then YAML; anything else is taken as data',
    )
    to_format: Literal["data", "json", "yaml", "toml", "csv", "tsv", "lines"] = pydantic.Field(
        "data", alias="to", description='"data": only parse; a text format also writes `text`'
    )
    header: bool = pydantic.Field(True, description="CSV/TSV: the first row names the columns (rows become objects)")
    delimiter: str | None = pydantic.Field(None, description="CSV: the column separator (default ',')")
    indent: int = pydantic.Field(2, ge=0, description="JSON: indentation (0 for one line)")


class ConvertOutput(pydantic.BaseModel):
    data: Any = None
    text: str | None = None


def _delimiter(fmt: str, delimiter: str | None) -> str:
    return "\t" if fmt == "tsv" else delimiter or ","


def parse_text(text: str, fmt: str, header: bool = True, delimiter: str | None = None) -> Any:
    if fmt == "auto":
        try:
            return json.loads(text)
        except ValueError:
            return yaml.safe_load(text)
    if fmt == "json":
        return json.loads(text)
    if fmt == "yaml":
        return yaml.safe_load(text)
    if fmt == "toml":
        return tomllib.loads(text)
    if fmt == "lines":
        return text.splitlines()
    rows = csv.reader(io.StringIO(text), delimiter=_delimiter(fmt, delimiter))
    if not header:
        return [row for row in rows]
    columns = next(rows, None)
    if columns is None:
        return []
    return [dict(zip(columns, row, strict=False)) for row in rows]


def write_text(data: Any, fmt: str, header: bool = True, delimiter: str | None = None, indent: int = 2) -> str:
    if fmt == "json":
        return json.dumps(data, indent=indent or None, ensure_ascii=False, default=str) + "\n"
    if fmt == "yaml":
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    if fmt == "toml":
        if not isinstance(data, dict):
            raise ValueError("TOML needs a mapping")
        return tomli_w.dumps(data)
    if fmt == "lines":
        if not isinstance(data, list):
            raise ValueError("lines needs a list")
        return "".join(f"{item}\n" for item in data)
    if not isinstance(data, list):
        raise ValueError(f"{fmt.upper()} needs a list of rows")
    out = io.StringIO()
    if data and all(isinstance(row, dict) for row in data):
        columns = list(dict.fromkeys(key for row in data for key in row))
        writer = csv.DictWriter(out, columns, delimiter=_delimiter(fmt, delimiter), lineterminator="\n")
        if header:
            writer.writeheader()
        writer.writerows(data)
    else:
        writer = csv.writer(out, delimiter=_delimiter(fmt, delimiter), lineterminator="\n")
        for row in data:
            if not isinstance(row, (list, tuple)):
                raise ValueError(f"{fmt.upper()} rows must all be objects or all be lists")
            writer.writerow(row)
    return out.getvalue()


@register_processor("convert")
class ConvertProcessor(FlowProcessor):
    """
    Converts between text formats and data: parses JSON, YAML, TOML, CSV, TSV or lines,
    and writes data as any of them. The output has the data and, for a text format, the text.
    """

    config_model = ConvertConfig
    output_model = ConvertOutput
    title = "Convert format"
    category = "data"
    icon = "arrow-left-right"

    def process(self, input_data: Any, ctx: FlowContext) -> ConvertOutput:
        c: ConvertConfig = self.config
        content = input_data if c.content is None else c.content
        if c.from_format == "data" or (c.from_format == "auto" and not isinstance(content, str)):
            data = content
        else:
            if not isinstance(content, str):
                raise ValueError(f"Cannot parse {type(content).__name__} as {c.from_format}: expected text")
            data = parse_text(content, c.from_format, c.header, c.delimiter)
        if c.to_format == "data":
            return ConvertOutput(data=data)
        return ConvertOutput(data=data, text=write_text(data, c.to_format, c.header, c.delimiter, c.indent))

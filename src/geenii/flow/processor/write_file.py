import json
import os
from collections.abc import Generator
from pathlib import Path
from typing import Any, Literal

import pydantic
import tomli_w
import yaml

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor

FORMAT_BY_SUFFIX = {".json": "json", ".toml": "toml", ".yaml": "yaml", ".yml": "yaml"}


class WriteFileConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    path: str
    content: Any = pydantic.Field(None, description="Text, or data to write as JSON/YAML/TOML; default: the step input")
    format: Literal["auto", "text", "json", "yaml", "toml"] = pydantic.Field(
        "auto", description='"auto": text for strings, else by file extension (JSON if unknown)'
    )
    mode: Literal["overwrite", "append", "create"] = pydantic.Field(
        "overwrite", description='"create" fails if the file exists'
    )
    encoding: str = "utf-8"
    mkdirs: bool = pydantic.Field(True, description="Create missing parent directories")


class WriteFileOutput(pydantic.BaseModel):
    path: str
    size: int


def render(content: Any, fmt: str) -> str:
    if fmt == "text":
        return content if isinstance(content, str) else str(content)
    if fmt == "json":
        return json.dumps(content, indent=2, ensure_ascii=False, default=str) + "\n"
    if fmt == "yaml":
        return yaml.safe_dump(content, sort_keys=False, allow_unicode=True)
    if not isinstance(content, dict):
        raise ValueError("TOML needs a mapping")
    return tomli_w.dumps(content)


@register_processor("write_file")
class WriteFileProcessor(FlowProcessor):
    """Writes a text file: text as is, data as JSON, YAML or TOML (by `format` or the file extension)."""

    config_model = WriteFileConfig
    output_model = WriteFileOutput
    title = "Write file"
    category = "io"
    icon = "file-pen"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, WriteFileOutput]:
        c: WriteFileConfig = self.config
        content = input_data if c.content is None else c.content
        fmt = c.format
        if fmt == "auto":
            fmt = "text" if isinstance(content, str) else FORMAT_BY_SUFFIX.get(Path(c.path).suffix.lower(), "json")
        text = render(content, fmt)
        path = Path(c.path).expanduser().resolve()
        if c.mkdirs:
            path.parent.mkdir(parents=True, exist_ok=True)
        yield StepEvent("log", f"Writing {path} ({len(text)} characters, {c.mode})")
        if c.mode == "append":
            with path.open("a", encoding=c.encoding) as f:
                f.write(text)
        else:
            flags = "x" if c.mode == "create" else "w"
            tmp = path if c.mode == "create" else path.with_name(f".{path.name}.tmp")
            with tmp.open(flags, encoding=c.encoding) as f:
                f.write(text)
            if tmp != path:
                os.replace(tmp, path)
        return WriteFileOutput(path=str(path), size=path.stat().st_size)

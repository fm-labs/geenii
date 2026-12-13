import time
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor
from geenii.flow.duration import to_seconds


class ListFilesConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    path: str = pydantic.Field(".", description="The directory to list")
    pattern: str = pydantic.Field("*", description='Glob, e.g. "*.csv"; "**/*.csv" with recursive')
    recursive: bool = pydantic.Field(False, description="Also list subdirectories")
    include_dirs: bool = pydantic.Field(False, description="List directories too")
    include_hidden: bool = pydantic.Field(False, description="List names starting with a dot")
    min_age: str | None = pydantic.Field(None, description="Only files not changed for this long, e.g. 30s, 5m")
    max_age: str | None = pydantic.Field(None, description="Only files changed within this long, e.g. 1d")
    min_size: int | None = pydantic.Field(None, ge=0, description="Bytes")
    max_size: int | None = pydantic.Field(None, ge=0, description="Bytes")
    sort: Literal["name", "-name", "modified", "-modified", "size", "-size"] = pydantic.Field(
        "name", description='"-" sorts descending'
    )
    limit: int | None = pydantic.Field(None, ge=1, description="At most this many files (after sorting)")

    @pydantic.field_validator("min_age", "max_age")
    @classmethod
    def _duration(cls, v: str | None) -> str | None:
        to_seconds(v)
        return v


class FileInfo(pydantic.BaseModel):
    path: str
    name: str
    size: int
    modified: str
    is_dir: bool = False


class ListFilesOutput(pydantic.BaseModel):
    files: list[FileInfo]
    count: int


@register_processor("list_files")
class ListFilesProcessor(FlowProcessor):
    """
    Lists files in a directory by glob, with size and modification time, filtered by age and size.
    To handle each file once, follow it with detect_duplicate keyed on path and modified.
    """

    config_model = ListFilesConfig
    output_model = ListFilesOutput
    title = "List files"
    category = "io"
    icon = "folder-search"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, ListFilesOutput]:
        c: ListFilesConfig = self.config
        root = Path(c.path).expanduser().resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Not a directory: {root}")
        yield StepEvent("log", f"Listing {root} ({c.pattern}{', recursive' if c.recursive else ''})")
        min_age, max_age = to_seconds(c.min_age), to_seconds(c.max_age)
        now = time.time()
        found = []
        for p in root.rglob(c.pattern) if c.recursive else root.glob(c.pattern):
            rel = p.relative_to(root)
            if not c.include_hidden and any(part.startswith(".") for part in rel.parts):
                continue
            is_dir = p.is_dir()
            if is_dir and not c.include_dirs:
                continue
            try:
                st = p.stat()
            except OSError:
                continue  # removed meanwhile
            age = now - st.st_mtime
            size = 0 if is_dir else st.st_size
            if (min_age is not None and age < min_age) or (max_age is not None and age > max_age):
                continue
            if (c.min_size is not None and size < c.min_size) or (c.max_size is not None and size > c.max_size):
                continue
            found.append((p, st.st_mtime, size, is_dir))
        key = c.sort.lstrip("-")
        found.sort(
            key=lambda f: f[1] if key == "modified" else f[2] if key == "size" else str(f[0]),
            reverse=c.sort.startswith("-"),
        )
        if c.limit is not None:
            found = found[: c.limit]
        files = [
            FileInfo(
                path=str(p),
                name=p.name,
                size=size,
                modified=datetime.fromtimestamp(mtime, UTC).isoformat(),
                is_dir=is_dir,
            )
            for p, mtime, size, is_dir in found
        ]
        return ListFilesOutput(files=files, count=len(files))

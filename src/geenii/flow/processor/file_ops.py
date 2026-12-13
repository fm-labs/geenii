import shutil
from collections.abc import Generator
from pathlib import Path
from typing import Any, Literal

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor


class FileOpsConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    operation: Literal["copy", "move", "delete", "mkdir"]
    source: str | list[str] | None = pydantic.Field(
        None, description="The path, or several (copy, move, delete); mkdir: the directory to make"
    )
    destination: str | None = pydantic.Field(
        None,
        description="copy, move: the target path, or a directory to put the sources in "
        "(an existing directory, a path ending in '/', or always with several sources)",
    )
    conflict: Literal["fail", "replace", "skip", "rename"] = pydantic.Field(
        "fail", description="When the target exists. rename: add _1, _2... to the name"
    )
    recursive: bool = pydantic.Field(False, description="delete: also remove directories with their contents")
    missing_ok: bool = pydantic.Field(False, description="delete: a missing source is not an error")

    @pydantic.model_validator(mode="after")
    def _paths(self):
        if not self.source:
            raise ValueError("source is required")
        if self.operation in ("copy", "move") and not self.destination:
            raise ValueError(f"{self.operation} needs a destination")
        if self.operation == "mkdir" and isinstance(self.source, list) and len(self.source) != 1:
            raise ValueError("mkdir makes one directory")
        return self


class FileOpResult(pydantic.BaseModel):
    source: str
    destination: str | None = None
    status: Literal["done", "skipped", "missing"]


class FileOpsOutput(pydantic.BaseModel):
    operation: str
    results: list[FileOpResult]
    count: int


def _guard(path: Path):
    """Refuse to touch the filesystem root or the home directory itself"""
    if path == Path(path.anchor) or path == Path.home().resolve():
        raise ValueError(f"Refusing to change {path}")


def free_name(path: Path) -> Path:
    n = 1
    while True:
        candidate = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not candidate.exists():
            return candidate
        n += 1


def _remove(path: Path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


@register_processor("file_ops")
class FileOpsProcessor(FlowProcessor):
    """
    Copies, moves or deletes files and directories, or makes a directory.
    `conflict` says what to do when a target exists (NiFi PutFile's conflict resolution).
    """

    config_model = FileOpsConfig
    output_model = FileOpsOutput
    title = "File operations"
    category = "io"
    icon = "folder-cog"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, FileOpsOutput]:
        c: FileOpsConfig = self.config
        sources = [c.source] if isinstance(c.source, str) else list(c.source)
        paths = [Path(s).expanduser().resolve() for s in sources]
        for p in paths:
            _guard(p)
        results: list[FileOpResult] = []

        if c.operation == "mkdir":
            existed = paths[0].is_dir()
            paths[0].mkdir(parents=True, exist_ok=True)
            results.append(FileOpResult(source=str(paths[0]), status="skipped" if existed else "done"))

        elif c.operation == "delete":
            for p in paths:
                if not p.exists() and not p.is_symlink():
                    if not c.missing_ok:
                        raise FileNotFoundError(f"No such file or directory: {p}")
                    results.append(FileOpResult(source=str(p), status="missing"))
                    continue
                if p.is_dir() and not p.is_symlink() and not c.recursive:
                    raise IsADirectoryError(f"{p} is a directory; set recursive: true to delete it")
                yield StepEvent("log", f"Deleting {p}")
                _remove(p)
                results.append(FileOpResult(source=str(p), status="done"))

        else:
            dest = Path(c.destination).expanduser().resolve()
            into_dir = dest.is_dir() or c.destination.endswith(("/", "\\")) or len(paths) > 1
            for p in paths:
                if not p.exists():
                    raise FileNotFoundError(f"No such file or directory: {p}")
                target = dest / p.name if into_dir else dest
                _guard(target)
                if target == p:
                    raise ValueError(f"{p}: source and destination are the same")
                if target.exists() or target.is_symlink():
                    if c.conflict == "fail":
                        raise FileExistsError(f"{target} exists (set conflict to replace, skip or rename)")
                    if c.conflict == "skip":
                        results.append(FileOpResult(source=str(p), destination=str(target), status="skipped"))
                        continue
                    if c.conflict == "rename":
                        target = free_name(target)
                    else:
                        _remove(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                yield StepEvent("log", f"{c.operation.capitalize()} {p} -> {target}")
                if c.operation == "move":
                    shutil.move(str(p), str(target))
                elif p.is_dir():
                    shutil.copytree(p, target, symlinks=True)
                else:
                    shutil.copy2(p, target)
                results.append(FileOpResult(source=str(p), destination=str(target), status="done"))

        return FileOpsOutput(operation=c.operation, results=results, count=sum(r.status == "done" for r in results))

import tarfile
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import Any, Literal

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor

ArchiveFormat = Literal["zip", "tar", "tar.gz"]


class ArchiveConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    operation: Literal["pack", "unpack"]
    archive: str = pydantic.Field(..., description="The archive file")
    sources: str | list[str] | None = pydantic.Field(
        None, description="pack: files and directories to add (directories with their contents)"
    )
    destination: str | None = pydantic.Field(None, description="unpack: the directory to extract to")
    format: Literal["auto", "zip", "tar", "tar.gz"] = pydantic.Field(
        "auto", description='"auto": by the archive\'s file extension'
    )
    overwrite: bool = pydantic.Field(False, description="pack: replace an existing archive")

    @pydantic.model_validator(mode="after")
    def _paths(self):
        if self.operation == "pack" and not self.sources:
            raise ValueError("pack needs sources")
        if self.operation == "unpack" and not self.destination:
            raise ValueError("unpack needs a destination")
        return self


class ArchiveOutput(pydantic.BaseModel):
    archive: str
    files: list[str]
    count: int


def archive_format(path: Path, fmt: str) -> str:
    if fmt != "auto":
        return fmt
    name = path.name.lower()
    if name.endswith(".zip"):
        return "zip"
    if name.endswith((".tar.gz", ".tgz")):
        return "tar.gz"
    if name.endswith(".tar"):
        return "tar"
    raise ValueError(f"Cannot tell the archive format of {path.name}; set format")


def _members(sources: list[Path]) -> list[tuple[Path, str]]:
    """(file, name in the archive): each source by its own name, directories with their contents"""
    members = []
    for src in sources:
        if not src.exists():
            raise FileNotFoundError(f"No such file or directory: {src}")
        if src.is_dir():
            for f in sorted(src.rglob("*")):
                if f.is_file():
                    members.append((f, f"{src.name}/{f.relative_to(src).as_posix()}"))
        else:
            members.append((src, src.name))
    return members


def _inside(root: Path, name: str) -> Path:
    target = (root / name).resolve()
    if target != root and root not in target.parents:
        raise ValueError(f"Archive entry '{name}' would be extracted outside {root}")
    return target


@register_processor("archive")
class ArchiveProcessor(FlowProcessor):
    """
    Packs files and directories into a zip or tar(.gz) archive, or unpacks one.
    Unpacking refuses entries that would land outside the destination.
    """

    config_model = ArchiveConfig
    output_model = ArchiveOutput
    title = "Archive"
    category = "io"
    icon = "archive"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, ArchiveOutput]:
        c: ArchiveConfig = self.config
        archive = Path(c.archive).expanduser().resolve()
        fmt = archive_format(archive, c.format)
        if c.operation == "pack":
            sources = [c.sources] if isinstance(c.sources, str) else list(c.sources)
            members = _members([Path(s).expanduser().resolve() for s in sources])
            if archive.exists() and not c.overwrite:
                raise FileExistsError(f"{archive} exists (set overwrite: true)")
            archive.parent.mkdir(parents=True, exist_ok=True)
            yield StepEvent("log", f"Packing {len(members)} file(s) into {archive}")
            tmp = archive.with_name(f".{archive.name}.tmp")
            if fmt == "zip":
                with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                    for f, name in members:
                        z.write(f, name)
            else:
                with tarfile.open(tmp, "w:gz" if fmt == "tar.gz" else "w") as t:
                    for f, name in members:
                        t.add(f, name, recursive=False)
            tmp.replace(archive)
            names = [name for _, name in members]
        else:
            dest = Path(c.destination).expanduser().resolve()
            dest.mkdir(parents=True, exist_ok=True)
            yield StepEvent("log", f"Unpacking {archive} into {dest}")
            if fmt == "zip":
                with zipfile.ZipFile(archive) as z:
                    infos = [i for i in z.infolist() if not i.is_dir()]
                    for i in z.infolist():
                        _inside(dest, i.filename)
                    z.extractall(dest)
                    names = [i.filename for i in infos]
            else:
                with tarfile.open(archive, "r:*") as t:
                    files = [m for m in t.getmembers() if m.isfile()]
                    for m in t.getmembers():
                        _inside(dest, m.name)
                    t.extractall(dest, filter="data")
                    names = [m.name for m in files]
        return ArchiveOutput(archive=str(archive), files=names, count=len(names))

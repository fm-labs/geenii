import hashlib
import json
from pathlib import Path
from typing import Any, Literal

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, register_processor

CHUNK = 1 << 20


class HashConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    path: str | None = pydantic.Field(None, description="A file to hash")
    content: Any = pydantic.Field(
        None, description="Or: text, or data (hashed as canonical JSON); default: the step input"
    )
    algorithm: Literal["sha256", "sha512", "sha1", "md5", "blake2b"] = "sha256"

    @pydantic.model_validator(mode="after")
    def _not_both(self):
        if self.path is not None and self.content is not None:
            raise ValueError("set path or content, not both")
        return self


class HashOutput(pydantic.BaseModel):
    algorithm: str
    hash: str
    size: int
    path: str | None = None


def canonical_bytes(content: Any) -> bytes:
    if isinstance(content, bytes):
        return content
    if isinstance(content, str):
        return content.encode()
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


@register_processor("hash")
class HashProcessor(FlowProcessor):
    """
    Hashes a file, text, or data (as canonical JSON, so equal data hashes equal).
    Useful for checksums and to notice changes.
    """

    config_model = HashConfig
    output_model = HashOutput
    title = "Hash"
    category = "data"
    icon = "fingerprint"

    def process(self, input_data: Any, ctx: FlowContext) -> HashOutput:
        c: HashConfig = self.config
        h = hashlib.new(c.algorithm)
        if c.path is not None:
            path = Path(c.path).expanduser().resolve()
            size = 0
            with path.open("rb") as f:
                while chunk := f.read(CHUNK):
                    h.update(chunk)
                    size += len(chunk)
            return HashOutput(algorithm=c.algorithm, hash=h.hexdigest(), size=size, path=str(path))
        data = canonical_bytes(input_data if c.content is None else c.content)
        h.update(data)
        return HashOutput(algorithm=c.algorithm, hash=h.hexdigest(), size=len(data))

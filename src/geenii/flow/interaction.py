"""
User interactions inside a flow run.

A step asks with ctx.interact(...). The answer comes from (in this order): a
stored answer (when the run is resumed), a live responder (the CLI's terminal
prompt, a test stub), a live delivery while the step blocks (tool approvals in
the daemon), or else the run suspends with status `waiting` until the
interaction is answered.
"""

from collections.abc import Callable
from typing import Any, Literal

import jsonschema
import pydantic

InteractionKind = Literal["approve", "choice", "input", "form"]

APPROVE_WORDS = {"y", "yes", "true", "1", "ok", "approve", "approved", "allow"}
REJECT_WORDS = {"n", "no", "false", "0", "reject", "rejected", "deny"}


class Interaction(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(populate_by_name=True, serialize_by_alias=True)

    id: str = pydantic.Field(description='"<step_id>:<key>", deterministic so a resumed step finds its answer')
    kind: InteractionKind = "approve"
    prompt: str
    choices: list[str] | None = None
    input_schema: dict | None = pydantic.Field(None, alias="schema", description='JSON schema for "input"/"form"')
    default: Any = None
    timeout: float | None = pydantic.Field(
        None, description="Seconds to wait while a step blocks for the answer; then the default, or the step fails"
    )
    secret: bool = pydantic.Field(False, description="Redact the answer in events and don't store it")
    step_id: str | None = None
    tool: dict | None = pydantic.Field(None, description="Tool approvals: {name, arguments} of the call")


# A live responder answers an interaction right away (blocking), e.g. a terminal prompt
Responder = Callable[[Interaction], Any]


class InvalidAnswer(ValueError):
    pass


def validate_answer(interaction: Interaction, answer: Any) -> Any:
    """Check and normalize an answer for the interaction's kind. Raises InvalidAnswer."""
    kind = interaction.kind
    if kind == "approve":
        if isinstance(answer, bool):
            return answer
        word = str(answer).strip().lower()
        if word in APPROVE_WORDS:
            return True
        if word in REJECT_WORDS:
            return False
        raise InvalidAnswer(f"Expected yes or no, got {answer!r}")
    if kind == "choice":
        if interaction.choices and answer not in interaction.choices:
            raise InvalidAnswer(f"Expected one of {', '.join(interaction.choices)}, got {answer!r}")
        return answer
    if interaction.input_schema:
        try:
            jsonschema.validate(answer, interaction.input_schema)
        except jsonschema.ValidationError as e:
            raise InvalidAnswer(f"Invalid answer: {e.message}") from None
    elif kind == "form" and not isinstance(answer, dict):
        raise InvalidAnswer("Expected an object")
    return answer

"""Exceptions of the flow engine (in their own module so every flow module can import them)."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from geenii.flow.interaction import Interaction


class FlowError(Exception):
    pass


class FlowDefinitionError(FlowError):
    """An invalid flow definition. `diagnostics` holds the problems as structured Diagnostics."""

    def __init__(self, message: str, diagnostics: list | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or []


class FlowAborted(Exception):
    """Raised by FlowContext.abort() to stop the flow."""


class FlowCancelled(Exception):
    """Raised inside a step when the run was cancelled (or the step timed out) and the step stopped early."""


class FlowSuspended(Exception):
    """
    Raised by ctx.interact() when an interaction needs an answer and nobody can answer it now.
    The step ends as `waiting` and the run is suspended until the interaction is answered.
    """

    def __init__(self, interaction: "Interaction"):
        super().__init__(f"Waiting for interaction '{interaction.id}'")
        self.interaction = interaction

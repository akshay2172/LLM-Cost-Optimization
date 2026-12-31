"""Your model selection policy. No generated answers or scoring labels are available here."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .rules import RequestView


def choose_model(request: "RequestView", eligible: tuple[str, ...]) -> str | None:
    """Return 'small', 'reference' or None to abstain.

    Only automatic requests reach this function. The lab treats abstention as a request
    for the reference model, subject to the same eligibility checks. Study development
    results by task before trying a narrow rule. Do not hard-code the example texts.
    """
    return None

"""Narrow offline routing policy and verifiable live task contracts."""

import operator
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .rules import RequestView


def choose_model(request: "RequestView", eligible: tuple[str, ...]) -> str | None:
    # Short binary classifications with explicit alternatives and no history.
    if (
        "small" in eligible
        and not request.history
        and request.task == "classification"
        and request.output.kind == "enum"
        and len(request.output.choices) == 2
        and request.evidence_count == 2
        and len(request.question) <= 160
    ):
        return "small"
    return None


def expected(question: str) -> str | None:
    """Only requests with a fully machine-checkable answer. Never evaluate input code."""
    text = question.strip()
    if m := re.fullmatch(
        r"(?:what is |calculate )?(-?\d{1,6}) *([+*-]) *(-?\d{1,6})\??(?: (?:answer|return) only the number\.?)?",
        text,
        re.I | re.ASCII,
    ):
        op = {"+": operator.add, "-": operator.sub, "*": operator.mul}[m[2]]
        return str(op(int(m[1]), int(m[3])))
    if m := re.fullmatch(r"(uppercase|lowercase): ([a-zA-Z ]{1,100})", text, re.ASCII | re.I):
        return m[2].upper() if m[1].lower() == "uppercase" else m[2].lower()
    if m := re.fullmatch(r"sort ascending: (\d{1,6}(?:, *\d{1,6}){1,15})", text, re.ASCII | re.I):
        return ", ".join(map(str, sorted(map(int, m[1].split(",")))))
    return None

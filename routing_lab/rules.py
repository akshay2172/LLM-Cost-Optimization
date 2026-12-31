"""Opt-in routing experiment. Enforce constraints independently of the student's decision."""

from collections.abc import Callable
from dataclasses import dataclass

from gateway.contracts import Message

from .corpus import Format


@dataclass(frozen=True)
class RequestView:
    task: str
    question: str
    history: tuple[Message, ...]
    evidence_count: int
    output: Format
    max_tokens: int


@dataclass(frozen=True)
class Option:
    name: str
    prompt_tokens: int
    capacity: int
    formats: frozenset[str] = frozenset({"enum", "word", "integer"})
    local: bool = True

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name or type(self.local) is not bool:
            raise ValueError("Invalid deployment or location")
        if not isinstance(self.formats, frozenset):
            raise ValueError("Use an immutable set of output formats")
        if any(type(n) is not int or n < 1 for n in [self.prompt_tokens, self.capacity]):
            raise ValueError("Invalid model context or prompt token count")


@dataclass(frozen=True)
class Constraints:
    # In the lab all permissions come from the experiment, never the prompt.
    requested: str = "auto"
    allowed: frozenset[str] = frozenset({"small", "reference"})
    local_only: bool = True
    allow_second_attempt: bool = False
    replay_safe: bool = False

    def __post_init__(self):
        if not isinstance(self.allowed, frozenset) or not isinstance(self.requested, str):
            raise ValueError("Specify a model and an immutable set of permitted aliases")
        if any(
            type(flag) is not bool
            for flag in (self.local_only, self.allow_second_attempt, self.replay_safe)
        ):
            raise ValueError("Permission flags must be booleans")


@dataclass(frozen=True)
class Decision:
    model: str
    reason: str


@dataclass(frozen=True)
class Result:
    text: str
    finish: str
    input_tokens: int
    output_tokens: int
    output_sent: bool = False

    def __post_init__(self):
        if type(self.output_sent) is not bool:
            raise ValueError("Delivery state must be a boolean")
        if not isinstance(self.text, str) or not isinstance(self.finish, str):
            raise ValueError("Malformed output")
        for n in (self.input_tokens, self.output_tokens):
            if type(n) is not int or n < 0:
                raise ValueError("Invalid token count")

    def valid(self, fmt):
        return self.finish == "stop" and fmt.valid(self.text.strip())


class Ineligible(ValueError):
    pass


def eligible_models(view, options, limits):
    names = tuple(o.name for o in options)
    if len(names) != len(set(names)):
        raise ValueError("Ambiguous model configuration")
    if type(view.max_tokens) is not int or view.max_tokens <= 0:
        raise ValueError("Invalid output reservation")
    return tuple(
        o.name
        for o in options
        if o.name in limits.allowed
        and (not limits.local_only or o.local)
        and view.output.kind in o.formats
        and o.prompt_tokens + view.max_tokens <= o.capacity
    )


def decide(
    view: RequestView,
    options: tuple[Option, ...],
    limits: Constraints,
    choose: Callable[[RequestView, tuple[str, ...]], str | None],
) -> Decision:
    eligible = eligible_models(view, options, limits)
    if not eligible:
        raise Ineligible("No eligible deployment")
    if limits.requested != "auto":
        if limits.requested not in eligible:
            raise Ineligible("Pinned deployment unavailable. No substitution.")
        return Decision(limits.requested, "pinned")
    selected = choose(view, eligible)
    if selected is None:
        if "reference" not in eligible:
            raise Ineligible("Policy abstained and the reference model is not eligible")
        return Decision("reference", "abstained")
    if selected not in eligible:
        raise Ineligible("Policy selected an ineligible deployment")
    return Decision(selected, "policy")


def can_retry(
    view: RequestView, limits: Constraints, first: Decision, result: Result, full_reference: Option
) -> bool:
    """Permission for one buffered retry on bad format. No grading labels available."""
    if (
        limits.requested != "auto"
        or first.model != "small"
        or not limits.replay_safe
        or not limits.allow_second_attempt
        or result.output_sent
    ):
        return False
    if result.finish not in {"stop", "length"} or result.valid(view.output):
        return False
    # A second attempt always uses the entire context. Recheck size and permission.
    return "reference" in eligible_models(view, (full_reference,), limits)

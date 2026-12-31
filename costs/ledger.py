"""The accounting contract. Amounts are USD, prices are USD per million tokens."""

from datetime import UTC, date
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

ZERO = Decimal("0")
MILLION = Decimal("1000000")


def exact(value):
    if type(value) not in (str, int, Decimal):
        raise ValueError("Use a decimal string for money")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid amount") from exc


def portable(value):
    if "\x00" in value or not value.strip():
        raise ValueError("Expected a nonblank identifier without NUL")
    return value


Name = Annotated[str, Field(max_length=256), AfterValidator(portable)]
Count = Annotated[int, Field(ge=0, le=2_000_000_000)]
Price = Annotated[
    Decimal, Field(ge=0, le=1_000_000, max_digits=13, decimal_places=6), BeforeValidator(exact)
]
USD = Annotated[Decimal, Field(ge=0, max_digits=24, decimal_places=12), BeforeValidator(exact)]
Operation = Literal["generate", "embed", "validate", "route", "compress", "shadow"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class Tokens(Record):
    # Read and write are disjoint subsets of input. Reasoning, when included, is in output.
    input: Count
    output: Count
    read: Count = 0
    write: Count = 0

    @model_validator(mode="after")
    def subsets(self):
        if self.read + self.write > self.input:
            raise ValueError("Cached input exceeds total input")
        return self


class Card(Record):
    version: Name
    provider: Name
    model: Name
    start: AwareDatetime
    end: AwareDatetime
    input: Price
    output: Price
    read: Price | None = None
    write: Price | None = None

    @model_validator(mode="after")
    def interval(self):
        if self.end <= self.start:
            raise ValueError("Empty rate interval")
        return self

    def quote(self, t: Tokens) -> Decimal | None:
        if (t.read and self.read is None) or (t.write and self.write is None):
            return None
        return (
            (t.input - t.read - t.write) * self.input
            + t.read * (self.read or ZERO)
            + t.write * (self.write or ZERO)
            + t.output * self.output
        ) / MILLION


class Book:
    def __init__(self, cards=()):
        self.cards = tuple(sorted(cards, key=lambda c: (c.provider, c.model, c.start)))
        if len({c.version for c in self.cards}) != len(self.cards):
            raise ValueError("Card versions must be unique")
        for prev, cur in pairwise(self.cards):
            if (prev.provider, prev.model) == (cur.provider, cur.model) and prev.end > cur.start:
                raise ValueError("Overlapping rate intervals")

    @classmethod
    def read(cls, path):
        return cls(TypeAdapter(list[Card]).validate_json(Path(path).read_bytes()))

    def find(self, provider, model, at):
        return next(
            (
                c
                for c in self.cards
                if (provider, model) == (c.provider, c.model) and c.start <= at < c.end
            ),
            None,
        )


class Line(Record):
    operation: Operation = "generate"
    provider: Name
    model: Name
    outcome: Literal["ok", "failed", "truncated", "rejected"] = "ok"
    usage: Tokens | None = None
    source: Literal["provider", "recording", "fixture", "missing"] = "missing"
    card: Card | None = None
    invoice_usd: USD | None = None
    duration_ms: Count | None = None

    @model_validator(mode="after")
    def check_line(self):
        if self.card and (self.provider, self.model) != (self.card.provider, self.card.model):
            raise ValueError("Wrong rate for this deployment")
        if (self.usage is None) != (self.source == "missing"):
            raise ValueError("Usage provenance is inconsistent")
        if self.operation == "embed" and self.usage and self.usage.output:
            raise ValueError("The embedding tariff only accepts input tokens")
        return self

    @property
    def usd(self):
        if self.invoice_usd is not None:
            return self.invoice_usd
        if self.usage is not None and self.card:
            return self.card.quote(self.usage)
        return None

    @property
    def basis(self):
        if self.invoice_usd is not None:
            return "invoice"
        if self.usd is not None:
            return "estimate"
        return "unknown"


class Event(Record):
    tenant: Name
    app: Name
    scenario: Name
    request_id: UUID
    started: AwareDatetime
    status: Literal["ok", "failed", "truncated", "demo"]
    cache: Literal["bypass", "miss", "exact", "semantic"] = "bypass"
    method: Literal["observed", "paired", "estimated", "no_credit", "missing"]
    baseline: Line | None = None
    routed_full: Line | None = None
    attempts: tuple[Line, ...] = ()
    elapsed_ms: Count | None = None
    baseline_correct: bool | None = None
    correct: bool | None = None

    @property
    def day(self):
        return self.started.astimezone(UTC).date()

    @property
    def generations(self):
        return tuple(a for a in self.attempts if a.operation == "generate")

    @property
    def hit(self):
        return self.cache in {"exact", "semantic"}

    def lines(self):
        # Comparisons never appear among the paid calls.
        for name in ("baseline", "routed_full"):
            if (line := getattr(self, name)) is not None:
                yield name, 0, line
        for i, line in enumerate(self.attempts, start=1):
            yield "actual", i, line

    @model_validator(mode="after")
    def check_event(self):
        if (self.baseline_correct is None) != (self.correct is None):
            raise ValueError("Paired correctness requires both labels")
        for purpose, _, item in self.lines():
            if item.card and not item.card.start <= self.started < item.card.end:
                raise ValueError("Rate outside the request's pricing window")
            if purpose != "actual" and item.operation != "generate":
                raise ValueError("Baselines must refer to generations")
        if self.status == "demo" and (self.attempts or self.cache != "bypass"):
            raise ValueError("Demo has no paid activity")
        if self.hit and (self.generations or self.status != "ok"):
            raise ValueError("Served hits cannot contain a generation")
        if not self.hit and self.status == "ok":
            if not self.generations or self.generations[-1].outcome != "ok":
                raise ValueError("A successful miss requires a completed generation")
        if self.status == "truncated" and (
            not self.generations or self.generations[-1].outcome != "truncated"
        ):
            raise ValueError("Missing truncated generation")
        if self.status == "failed" and not self.attempts:
            raise ValueError("Record the failed call even with missing usage")
        if (self.method == "no_credit") != (self.status != "ok"):
            raise ValueError("Failed, partial and demo requests get zero baseline credit")
        if (self.baseline is None) != (self.method in {"missing", "no_credit"}):
            raise ValueError("Inconsistent baseline method")
        if self.method == "observed" and (self.hit or self.baseline != self.generations[0]):
            raise ValueError("Observed requires the original unoptimized call")
        if self.routed_full is not None:
            if not self.generations or self.status != "ok":
                raise ValueError("No first generation to compare")
            first = self.generations[0]
            if (first.provider, first.model) != (self.routed_full.provider, self.routed_full.model):
                raise ValueError("Compare compression on the same deployment")
        return self


class Overhead(Record):
    tenant: Name
    scenario: Name
    day: date
    cache_usd: USD
    compute_usd: USD
    logging_usd: USD
    basis: Literal["scenario", "allocated"]

    @property
    def usd(self):
        return self.cache_usd + self.compute_usd + self.logging_usd


def summarize(events, overhead: Overhead | None):
    """One tenant, scenario and UTC day. Never infer missing coverage as zero."""
    events = tuple(events)
    groups = {(r.tenant, r.scenario, r.day) for r in events}
    if overhead:
        groups.add((overhead.tenant, overhead.scenario, overhead.day))
    if len(groups) != 1 or len({r.request_id for r in events}) != len(events):
        raise ValueError("Use one group with unique request IDs")
    lines = [a for r in events for a in r.attempts]
    unknown = sum(a.usd is None for a in lines)
    known = sum((a.usd for a in lines if a.usd is not None), ZERO)
    generation = sum(
        (a.usd for a in lines if a.operation == "generate" and a.usd is not None), ZERO
    )
    embedding = sum((a.usd for a in lines if a.operation == "embed" and a.usd is not None), ZERO)
    refs = [
        ZERO if r.method == "no_credit" else r.baseline.usd if r.baseline else None for r in events
    ]
    base = None if None in refs else sum(refs, ZERO)
    actual = None if unknown or overhead is None else known + overhead.usd
    delta = base - actual if base is not None and actual is not None else None
    return {
        "requests": len(events),
        "hits": sum(r.hit for r in events),
        "retries": sum(max(0, len(r.generations) - 1) for r in events),
        "unknown_calls": unknown,
        "missing_baselines": refs.count(None),
        "estimated_calls": sum(a.basis == "estimate" for a in lines),
        "invoice_calls": sum(a.basis == "invoice" for a in lines),
        "missing_usage": sum(a.usage is None for a in lines),
        "known_calls_usd": known,
        "known_generation_usd": generation,
        "known_embedding_usd": embedding,
        "known_other_usd": known - generation - embedding,
        "baseline_usd": base,
        "overhead_usd": None if overhead is None else overhead.usd,
        "total_usd": actual,
        "net_usd": delta,
        "quality_gains": sum(r.baseline_correct is False and r.correct is True for r in events),
        "quality_losses": sum(r.baseline_correct is True and r.correct is False for r in events),
    }

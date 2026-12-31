"""Matched cost scenarios. The saved token counts are real. All prices here are fictional."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .ledger import Book, Event, Line, Overhead, Tokens

DAY = datetime(2026, 1, 15, 10, tzinfo=UTC)
RATES = Path(__file__).with_name("example_rates.json")
TENANT = "lab"


def identity(scenario, key):
    return dict(
        tenant=TENANT,
        app="tutorial",
        started=DAY,
        scenario=scenario,
        request_id=uuid5(NAMESPACE_URL, f"gateway/lab/{scenario}/{key}"),
    )


def costs(scenario, *, cache="0", compute="0", logging="0"):
    return Overhead(
        tenant=TENANT,
        scenario=scenario,
        day=DAY.date(),
        cache_usd=cache,
        compute_usd=compute,
        logging_usd=logging,
        basis="scenario",
    )


def fixture(book, scenario, mode):
    """Replicate the three-request example from the design with and without a paid retry."""
    ref = book.find("lab", "reference", DAY)
    answer = Line(
        provider="lab",
        model="reference",
        source="fixture",
        usage=Tokens(input=1000, output=1000),
        card=ref,
    )
    embedding = Line(
        operation="embed",
        provider="lab",
        model="encoder",
        source="fixture",
        usage=Tokens(input=1000, output=0),
        card=book.find("lab", "encoder", DAY),
    )
    events = []
    for i in range(3):
        attempts = [embedding]
        if i == 2 and mode != "standard":
            if mode == "paid_retry":
                failed = answer.model_copy(update={"outcome": "rejected"})
            elif mode == "missing_usage":
                failed = Line(provider="lab", model="reference", outcome="failed", card=ref)
            else:
                raise ValueError("Unknown example")
            attempts.append(failed)
        if i:
            attempts.append(answer)
        events.append(
            Event(
                **identity(scenario, i),
                status="ok",
                method="estimated",
                cache="miss" if i else "semantic",
                baseline=answer,
                routed_full=answer if i else None,
                attempts=tuple(attempts),
            )
        )
    return events, costs(scenario, cache="0.00025", compute="0.00010", logging="0.00005")


def replay(book, prefix, split):
    from routing_lab import policy
    from routing_lab.evaluate import run_arms
    from routing_lab.replay import load_records

    rows = [r for r in load_records() if r.case.split == split]
    arms = run_arms(rows, policy.choose_model)

    def generation(model, outcome):
        return Line(
            provider="lab",
            model=model,
            source="recording",
            outcome="ok" if outcome.finish == "stop" else "truncated",
            usage=Tokens(input=outcome.input_tokens, output=outcome.output_tokens),
            card=book.find("lab", model, DAY),
        )

    for name, runs in arms.items():
        scenario = f"{prefix}{split}.{name}"
        events = []
        for record, base, run in zip(rows, arms["reference_full"], runs, strict=True):
            attempts = tuple(generation(a.decision.model, a.outcome) for a in run.attempts)
            first = attempts[0].model
            ok = attempts[-1].outcome == "ok"
            events.append(
                Event(
                    **identity(scenario, run.case.key),
                    status="ok" if ok else "truncated",
                    method="paired" if ok else "no_credit",
                    baseline=generation("reference", base.last) if ok else None,
                    routed_full=generation(first, record.outputs[first, "full"]) if ok else None,
                    attempts=attempts,
                    baseline_correct=base.correct,
                    correct=run.correct,
                )
            )
        # A fixed illustrative CPU allocation per compact request, even when no copy is found.
        cpu = Decimal("0.000003") * len(events) if name.endswith("_compact") else Decimal(0)
        yield events, costs(scenario, compute=cpu)


def groups(*, label="", split=None, rates=RATES):
    book = Book.read(rates)
    prefix = label + "." if label else ""
    for mode in ("standard", "paid_retry", "missing_usage"):
        yield fixture(book, prefix + mode, mode)
    if split:
        yield from replay(book, prefix, split)

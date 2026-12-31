from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from costs.capture import usage
from costs.examples import DAY, RATES, costs, groups, identity
from costs.ledger import Book, Card, Event, Line, Tokens, summarize


def reference():
    return Book.read(RATES).find("lab", "reference", DAY)


def example(mode="standard"):
    return next((events, h) for events, h in groups() if h.scenario == mode)


def changed(event, **kwargs):
    return Event.model_validate(event.model_dump() | kwargs)


@pytest.mark.parametrize(
    ("mode", "known", "net", "unknown"),
    [
        ("standard", "0.0206", "0.009", 0),
        ("paid_retry", "0.0306", "-0.001", 0),
        ("missing_usage", "0.0206", None, 1),
    ],
)
def test_reconcile_by_hand(mode, known, net, unknown):
    events, overhead = example(mode)
    result = summarize(events, overhead)
    assert result["baseline_usd"] == Decimal("0.03")
    assert result["known_calls_usd"] == Decimal(known)
    assert result["overhead_usd"] == Decimal("0.0004")
    assert result["unknown_calls"] == unknown
    assert result["net_usd"] == (None if net is None else Decimal(net))
    assert result["retries"] == int(mode != "standard")
    assert result["hits"] == 1
    for e in events:
        assert Event.model_validate_json(e.model_dump_json()) == e


def test_no_fictitious_avoided_spend_on_failure():
    failed = Line(provider="one", model="foo", outcome="failed", invoice_usd="0.000123456789")
    r = Event(**identity("failure", 0), status="failed", method="no_credit", attempts=(failed,))
    result = summarize([r], costs("failure"))
    assert result["invoice_calls"] == 1 and result["baseline_usd"] == 0
    assert result["net_usd"] == -failed.usd
    assert summarize([r], None)["net_usd"] is None


def test_invoice_beats_modelled_amount_even_when_zero():
    line = Line(
        provider="lab",
        model="reference",
        usage=Tokens(input=20, output=3),
        card=reference(),
        source="provider",
        invoice_usd=0,
    )
    assert line.usd == 0 and line.basis == "invoice"


def test_prices_over_one_million_including_cache_components():
    t = Tokens(input=1_000_000, output=100_000, read=250_000, write=150_000)
    assert reference().quote(t) == Decimal("2.5")
    assert reference().quote(Tokens(input=1, output=0)) == Decimal("0.000002")
    assert Card.model_validate(reference().model_dump() | {"input": "0.000001"}).quote(
        Tokens(input=1, output=0)
    ) == Decimal("0.000000000001")


@pytest.mark.parametrize("key", ["read", "write"])
def test_missing_required_rate_is_unknown(key):
    card = Card.model_validate(reference().model_dump() | {key: None})
    assert card.quote(Tokens(input=9, output=4, **{key: 1})) is None
    assert card.quote(Tokens(input=9, output=4)) == Decimal("0.000050")


def test_no_price_no_savings_no_invented_zero():
    evs, h = example()
    no_rate = Line(
        provider="unknown", model="other", usage=Tokens(input=0, output=0), source="provider"
    )
    entry = changed(evs[1], attempts=(no_rate,), routed_full=None)
    assert summarize([entry], h)["net_usd"] is None
    entry = changed(evs[0], method="missing", baseline=None)
    result = summarize([entry], h)
    assert result["net_usd"] is None and result["total_usd"] == Decimal("0.0006")
    assert result["missing_baselines"] == 1


def test_effective_rates_and_expiration():
    a = reference()
    b = Card.model_validate(
        a.model_dump() | {"version": "v2", "start": a.end, "end": a.end + timedelta(days=1)}
    )
    book = Book([b, a])
    assert book.find("lab", "reference", a.start) == a
    assert book.find("lab", "reference", a.end) == b
    assert book.find("lab", "reference", b.end) is None
    assert book.find("other", "reference", a.start) is None
    with pytest.raises(ValueError):
        Book([a, a])
    with pytest.raises(ValueError):
        Book([a, b.model_copy(update={"start": a.start})])
    with pytest.raises(ValueError):
        changed(example()[0][0], started=a.end)


@pytest.mark.parametrize("invalid", [-1, 0.001, True, "abc", "NaN", "Infinity", "0.0000001"])
def test_reject_unsafe_rates(invalid):
    with pytest.raises(ValueError):
        Card.model_validate(reference().model_dump() | {"input": invalid})


@pytest.mark.parametrize(
    "bad",
    [
        {"input": True},
        {"output": -5},
        {"read": 5, "write": 6},
        {"read": -1},
        {"input": 2.0},
        {"output": None},
    ],
)
def test_invalid_counts(bad):
    with pytest.raises(ValidationError):
        Tokens.model_validate({"input": 10, "output": 3} | bad)


def test_contract_and_replay_guards():
    events, h = example()
    hit, miss, _ = events
    with pytest.raises(ValueError):
        changed(hit, attempts=miss.attempts)
    with pytest.raises(ValueError):
        changed(miss, attempts=())
    with pytest.raises(ValueError):
        changed(miss, method="no_credit")
    with pytest.raises(ValueError):
        changed(miss, started=datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        changed(miss, user_message="private")
    with pytest.raises(ValueError):
        summarize([hit, hit], h)
    with pytest.raises(ValueError):
        summarize([hit, changed(miss, tenant="other")], h)
    with pytest.raises(ValueError):
        changed(miss, correct=True)
    assert (
        changed(miss, started=datetime.fromisoformat("2026-01-15T03:01:00+05:30")).day.isoformat()
        == "2026-01-14"
    )


def test_phase3_quality_and_money_separate():
    scenarios = {h.scenario: summarize(events, h) for events, h in groups(split="holdout")}
    small = scenarios["holdout.small_full"]
    assert small["quality_losses"] == 4 and small["net_usd"] == Decimal("0.004255")
    assert scenarios["holdout.reference_full"]["net_usd"] == 0
    compact = scenarios["holdout.reference_compact"]
    assert compact["baseline_usd"] == Decimal("0.005652")
    assert compact["total_usd"] == Decimal("0.004808")
    assert compact["quality_losses"] == 0
    assert DAY.tzinfo == UTC


def test_token_breakdowns_are_disjoint():
    o = usage(
        "openai",
        {
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 4,
                "prompt_tokens_details": {"cached_tokens": 6},
                "completion_tokens_details": {"reasoning_tokens": 2},
            }
        },
    )
    a = usage(
        "anthropic",
        {
            "usage": {
                "input_tokens": 3,
                "cache_read_input_tokens": 6,
                "cache_creation_input_tokens": 1,
                "output_tokens": 4,
            }
        },
    )
    g = usage(
        "gemini",
        {
            "usageMetadata": {
                "promptTokenCount": 10,
                "cachedContentTokenCount": 6,
                "candidatesTokenCount": 2,
                "thoughtsTokenCount": 2,
            }
        },
    )
    assert o == g == Tokens(input=10, output=4, read=6)
    assert a == Tokens(input=10, output=4, read=6, write=1)


@pytest.mark.parametrize(
    ("vendor", "data"),
    [
        ("openai", {}),
        ("openai", {"usage": {"prompt_tokens": True, "completion_tokens": 2}}),
        (
            "openai",
            {
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "prompt_tokens_details": {"cached_tokens": 9},
                }
            },
        ),
        (
            "openai",
            {
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "prompt_tokens_details": {"cache_write_tokens": 1},
                }
            },
        ),
        ("anthropic", {"usage": {"input_tokens": True, "output_tokens": 1}}),
        (
            "anthropic",
            {"usage": {"input_tokens": 6, "cache_read_input_tokens": -1, "output_tokens": 1}},
        ),
        ("gemini", {"usageMetadata": {"promptTokenCount": 7, "thoughtsTokenCount": 8}}),
        (
            "gemini",
            {
                "usageMetadata": {
                    "promptTokenCount": 7,
                    "candidatesTokenCount": 3,
                    "toolUsePromptTokenCount": 1,
                }
            },
        ),
    ],
)
def test_missing_unsupported_or_invalid_breakdown(vendor, data):
    assert usage(vendor, data) is None


def test_local_rate_config_rejects_float_literals(tmp_path):
    raw = tmp_path / "rates.json"
    raw.write_text(RATES.read_text().replace('"input":"2"', '"input":2.2'))
    with pytest.raises(ValueError):
        Book.read(raw)


def test_reject_unsupported_audio_output():
    raw = {
        "prompt_tokens": 10,
        "completion_tokens": 1,
        "completion_tokens_details": {"audio_tokens": 1},
    }
    assert usage("openai", {"usage": raw}) is None

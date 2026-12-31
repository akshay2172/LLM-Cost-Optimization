from dataclasses import replace

import pytest

from routing_lab.corpus import Case, Format
from routing_lab.evaluate import compare, summary
from routing_lab.prompts import Prompt
from routing_lab.replay import Recorded, run_one
from routing_lab.rules import (
    Constraints,
    Decision,
    Ineligible,
    Option,
    RequestView,
    Result,
    can_retry,
    decide,
    eligible_models,
)

VIEW = RequestView("reasoning", "A number?", (), 1, Format("integer"), 16)
SMALL = Option("small", 84, 100)
REF = Option("reference", 85, 256)
AVAILABLE = (SMALL, REF)
LIMITS = Constraints()
RETRY = Constraints(allow_second_attempt=True, replay_safe=True)
D = Decision("small", "policy")
BAD = Result("the answer is 3", "stop", 84, 5)
GOOD = Result("3", "stop", 85, 1)


def forbidden(*args):
    raise AssertionError("A pinned or ineligible request cannot invoke the router")


def test_pin_bypasses_policy_and_forbids_substitution():
    pinned = replace(LIMITS, requested="small")
    assert decide(VIEW, AVAILABLE, pinned, forbidden) == Decision("small", "pinned")
    with pytest.raises(Ineligible):
        decide(VIEW, (REF,), pinned, forbidden)


@pytest.mark.parametrize(
    "patch",
    [{"local": False}, {"formats": frozenset({"enum"})}, {"capacity": 99}, {"prompt_tokens": 85}],
)
def test_eligibility_before_model_selection(patch):
    options = (replace(SMALL, **patch), REF)
    assert eligible_models(VIEW, options, LIMITS) == ("reference",)
    with pytest.raises(Ineligible):
        decide(VIEW, options, LIMITS, lambda *_: "small")


def test_permissions_apply_to_abstention_and_pins():
    limits = replace(LIMITS, allowed=frozenset({"small"}))
    assert eligible_models(VIEW, AVAILABLE, limits) == ("small",)
    with pytest.raises(Ineligible):
        decide(VIEW, AVAILABLE, limits, lambda *_: None)
    with pytest.raises(Ineligible):
        decide(VIEW, AVAILABLE, replace(limits, requested="reference"), forbidden)
    with pytest.raises(Ineligible):
        decide(VIEW, AVAILABLE, replace(limits, allowed=frozenset()), forbidden)


def test_abstention_is_conservative_by_default():
    assert decide(VIEW, AVAILABLE, LIMITS, lambda *_: None) == Decision("reference", "abstained")
    assert decide(VIEW, AVAILABLE, LIMITS, lambda *_: "small") == D
    with pytest.raises(Ineligible):
        decide(VIEW, AVAILABLE, LIMITS, lambda *_: "unknown")


def test_context_boundary_includes_output_reservation():
    assert eligible_models(VIEW, AVAILABLE, LIMITS) == ("small", "reference")
    assert eligible_models(replace(VIEW, max_tokens=17), AVAILABLE, LIMITS) == ("reference",)
    with pytest.raises(ValueError):
        eligible_models(VIEW, (REF, REF), LIMITS)


def test_permission_and_token_types():
    with pytest.raises(ValueError):
        replace(LIMITS, replay_safe="no")
    with pytest.raises(ValueError):
        replace(REF, local="yes")
    with pytest.raises(ValueError):
        replace(REF, prompt_tokens=0)
    with pytest.raises(ValueError):
        replace(BAD, output_tokens=-10)
    with pytest.raises(ValueError):
        replace(BAD, output_sent="no")


@pytest.mark.parametrize(
    "patch",
    [
        {"requested": "small"},
        {"allowed": frozenset({"small"})},
        {"allow_second_attempt": False},
        {"replay_safe": False},
    ],
)
def test_retry_must_be_permitted(patch):
    assert not can_retry(VIEW, replace(RETRY, **patch), D, BAD, REF)


@pytest.mark.parametrize(
    "reason", ["refusal", "timeout", "unknown", "interrupted", "safety", "network_error"]
)
def test_ambiguous_or_declined_never_replayed(reason):
    assert not can_retry(VIEW, RETRY, D, replace(BAD, finish=reason), REF)


def test_retry_boundaries_and_format_failures():
    assert can_retry(VIEW, RETRY, D, BAD, REF)
    assert can_retry(VIEW, RETRY, D, replace(GOOD, finish="length"), REF)
    assert not can_retry(VIEW, RETRY, D, replace(BAD, output_sent=True), REF)
    assert not can_retry(VIEW, RETRY, D, BAD, replace(REF, capacity=100))
    assert not can_retry(VIEW, RETRY, D, BAD, replace(REF, local=False))
    assert not can_retry(VIEW, RETRY, Decision("reference", "policy"), BAD, REF)


def recorded(small=BAD, reference=GOOD):
    prompt = Prompt("Answer briefly.", (), (), "A number?", "scope")
    case = Case("t", "dev", "reasoning", prompt, Format("integer"), "3")
    return Recorded(
        case,
        {
            ("small", "compact"): small,
            ("small", "full"): small,
            ("reference", "compact"): replace(reference, input_tokens=66),
            ("reference", "full"): reference,
        },
    )


def test_only_format_is_visible_to_recovery():
    syntactically_valid = replace(GOOD, text="999")
    result = run_one(recorded(syntactically_valid), "full", RETRY, lambda *_: "small")
    assert len(result.attempts) == 1
    assert not result.correct


def test_second_call_uses_full_prompt_and_is_counted_exactly_once():
    run = run_one(recorded(), "compact", RETRY, lambda *_: "small")
    assert [a.variant for a in run.attempts] == ["compact", "full"]
    assert run.correct
    stats = summary([run])
    assert stats["calls"] == 2 and stats["retries"] == 1
    assert stats["input_tokens"] == 169 and stats["output_tokens"] == 6
    assert stats["reference_calls"] == stats["small_calls"] == 1
    failed = run_one(recorded(BAD, BAD), "full", RETRY, lambda *_: "small")
    assert len(failed.attempts) == 2 and not failed.correct


def test_labels_and_responses_do_not_reach_the_decision():
    def controller(request, eligible):
        assert request == replace(VIEW, evidence_count=0)
        assert not any(hasattr(request, f) for f in ("expected", "split", "case", "id", "outputs"))
        assert eligible == ("small", "reference")
        return "reference"

    assert run_one(recorded(), "full", LIMITS, controller).correct


def test_win_cannot_cancel_loss_and_unequal_pairs_fail():
    ref = run_one(recorded(), "full", LIMITS, lambda *_: "reference")
    alt = run_one(recorded(), "full", LIMITS, lambda *_: "small")
    changed = replace(ref.case, key="u")
    report = compare([ref, replace(alt, case=changed)], [alt, replace(ref, case=changed)])
    assert report["wins"] == ["u"] and report["losses"] == ["t"]
    assert not report["no_observed_regressions"]
    with pytest.raises(ValueError):
        compare([ref], [replace(alt, case=changed)])
    with pytest.raises(ValueError):
        compare([ref], [])

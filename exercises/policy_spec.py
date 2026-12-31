"""An explicit practice suite. Run with python -m pytest exercises/policy_spec.py -q."""

import pytest

from cache_lab.examples import EXAMPLES, FAQ, FAQ_ANSWER
from cache_lab.policy import admit, choose
from cache_lab.store import Candidate


def test_empty():
    assert choose(FAQ, []) is None


def test_exact():
    assert choose(FAQ, [Candidate("exact", FAQ, 1.0)]) == "exact"


@pytest.mark.parametrize("pair", [ex for ex in EXAMPLES if not ex.reusable], ids=lambda ex: ex.name)
def test_reject_despite_similarity(pair):
    assert choose(pair.incoming, [Candidate("unsafe", pair.stored, 1.0)]) is None


def test_reviewed_positive_paraphrase():
    candidates = [Candidate("faq", FAQ, 0.947316)]
    assert choose("What does a TTL do for a Redis key?", candidates) == "faq"


def test_valid_reviewed_entry():
    assert admit(question=FAQ, answer=FAQ_ANSWER, finish="stop", reviewed=True)


@pytest.mark.parametrize(
    ("answer", "finish", "reviewed"),
    [
        ("", "stop", True),
        ("   ", "stop", True),
        (FAQ_ANSWER, "length", True),
        (FAQ_ANSWER, "stop", False),
    ],
)
def test_reject_ineligible_answer(answer, finish, reviewed):
    assert not admit(question=FAQ, answer=answer, finish=finish, reviewed=reviewed)

"""Development-only negative cases. A policy that always abstains passes these checks."""

import pytest

from cache_lab.dataset import corpus
from cache_lab.policy import choose
from cache_lab.review import CHECKS, check
from cache_lab.store import Candidate

ENTRIES, QUESTIONS, _ = corpus()
NEGATIVES = [q for q in QUESTIONS if q.split == "dev" and q.expected is None]


@pytest.mark.parametrize("case", NEGATIVES, ids=lambda c: c.key + "-" + c.kind)
def test_very_high_cosine_does_not_override_changed_meaning(case):
    family = case.key.split(".")[0]
    item = Candidate("test-fixture", ENTRIES[family]["question"], 1.0)
    assert choose(case.question, (item,)) is None


@pytest.mark.parametrize("example", [c for c in CHECKS if not c.expected], ids=lambda c: c.name)
def test_unusable_answer(example):
    assert check(example) is False

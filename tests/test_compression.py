from collections import Counter
from dataclasses import replace

import pytest

from gateway.contracts import Message
from routing_lab.corpus import load_cases, request_for
from routing_lab.prompts import Chunk, Prompt, compact_evidence

TEXT = 'Do not include the last 15 records.\n    quoted = "ALL"\n'
DOC = Chunk("faq", "v2", "sec1", "private-tag", TEXT, True)
HISTORY = (
    Message(role="user", content="Previous request"),
    Message(role="assistant", content="OK"),
)
PROMPT = Prompt(
    "Preserve every constraint", HISTORY, (DOC, DOC), "What changed?", "private-tag", True
)


def test_only_matching_adjacent_publication_is_removed():
    assert compact_evidence(()) == ()
    assert compact_evidence((DOC, DOC, DOC)) == (DOC,)
    other = replace(DOC, text="A different condition")
    assert compact_evidence((DOC, other, DOC)) == (DOC, other, DOC)
    assert compact_evidence((DOC, DOC, other, other, DOC)) == (DOC, other, DOC)


@pytest.mark.parametrize(
    "change",
    [
        {"source": "elsewhere"},
        {"revision": "v3"},
        {"chunk_id": "sec2"},
        {"scope": "other"},
        {"text": TEXT.lower()},
        {"text": TEXT.replace("not ", "")},
        {"text": TEXT.replace("15", "16")},
        {"text": TEXT.rstrip()},
        {"text": TEXT.replace("    ", " ")},
        {"deduplicable": False},
    ],
)
def test_near_duplicates_remain_even_at_identical_topic(change):
    original = (DOC, replace(DOC, **change))
    assert compact_evidence(original) == original


def test_repetition_can_have_meaning():
    repeated = replace(DOC, deduplicable=False)
    assert compact_evidence((repeated, repeated)) == (repeated, repeated)
    disallowed = replace(PROMPT, allow_compression=False)
    assert disallowed.render(compact=True) == disallowed.render(compact=False)


def test_preserve_roles_history_question_and_private_scope():
    full = PROMPT.render(compact=False)
    short = PROMPT.render(compact=True)
    assert full.messages[:-1] == short.messages[:-1]
    assert short.messages[0].content == PROMPT.system
    assert full.messages[-1].content.endswith(PROMPT.question)
    assert short.messages[-1].content.endswith(PROMPT.question)
    assert full.messages[-1].content.count(TEXT) == 2
    assert short.messages[-1].content.count(TEXT) == 1
    assert PROMPT.scope not in short.model_dump_json()
    assert len(PROMPT.evidence) == 2


@pytest.mark.parametrize("compact", [True, False])
def test_scope_checked_before_any_compression(compact):
    with pytest.raises(ValueError, match="does not belong"):
        replace(PROMPT, evidence=(DOC, replace(DOC, scope="other"))).render(compact=compact)


def test_incomplete_or_implicit_permission_rejected():
    with pytest.raises(TypeError):
        replace(DOC, deduplicable="yes")
    with pytest.raises(ValueError):
        replace(DOC, revision="")
    with pytest.raises(TypeError):
        replace(PROMPT, allow_compression=1).render(compact=True)
    with pytest.raises(ValueError):
        replace(PROMPT, question=" ").render(compact=True)


def test_dataset_balanced_and_control_prompts_unchanged():
    cases, _ = load_cases()
    assert len(cases) == 48
    assert set(Counter((c.split, c.task) for c in cases).values()) == {6}
    for split in ("dev", "holdout"):
        rows = [c for c in cases if c.split == split]
        assert len(rows) == 24
        changed = [
            c.key
            for c in rows
            if request_for(c, "small", "full") != request_for(c, "small", "compact")
        ]
        assert len(changed) == 16
        assert not set(changed).intersection({"receipts", "log", "weather", "library"})
    for c in cases:
        assert c.prompt.render(compact=True).messages[-1].content.endswith(c.prompt.question)

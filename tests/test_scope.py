from dataclasses import replace

import pytest

from cache_lab.scope import Context, Document, make_scope
from cache_lab.store import Space
from gateway.contracts import Chat, Message, Principal

KEY = b"only for tests"
P = Principal(tenant="a", app="desktop", subject="1", authz_epoch=1)
A = Document("a", "1", "digest-a")
B = Document("b", "1", "digest-b")
C = Context("provider", "model-v1", (A, B))
Q = Chat(
    model="pinned",
    messages=[
        Message(role="system", content="Return SQL"),
        Message(role="user", content="Table names?"),
        Message(role="assistant", content="users"),
        Message(role="user", content="Count users"),
    ],
)
BASE = make_scope(KEY, P, Q, C)


def test_question_is_excluded_but_not_prior_turns():
    for position in range(len(Q.messages)):
        messages = Q.messages.copy()
        messages[position] = messages[position].model_copy(update={"content": "New text"})
        changed = Q.model_copy(update={"messages": messages})
        assert (make_scope(KEY, P, changed, C) == BASE) == (position == len(Q.messages) - 1)


@pytest.mark.parametrize("field", ["tenant", "app", "subject", "authz_epoch"])
def test_owner_partition(field):
    changed = P.model_copy(update={field: 2 if field == "authz_epoch" else "2"})
    assert make_scope(KEY, changed, Q, C).owner != BASE.owner


@pytest.mark.parametrize(
    "update", [{"model": "different"}, {"temperature": 0.0}, {"max_tokens": 20}, {"stream": True}]
)
def test_settings(update):
    assert make_scope(KEY, P, Q.model_copy(update=update), C).context != BASE.context


@pytest.mark.parametrize(
    "other",
    [
        replace(C, documents=(A,)),
        replace(C, documents=(B, A)),
        replace(C, documents=(replace(A, revision="2"), B)),
        replace(C, documents=(replace(A, content_digest="changed"), B)),
        replace(C, locale="fr"),
        replace(C, policy_version="v2"),
        replace(C, template_version="v2"),
        replace(C, provider="new"),
        replace(C, model_revision="model-v2"),
    ],
)
def test_effective_context(other):
    assert make_scope(KEY, P, Q, other).context != BASE.context


def test_canonical_request_and_secret_rotation():
    reversed_json = dict(reversed(list(Q.model_dump().items())))
    assert make_scope(KEY, P, Chat(**reversed_json), C) == BASE
    assert make_scope(b"another key", P, Q, C) != BASE


@pytest.mark.parametrize("vector", [[0, 0], [1], [0, float("nan")], [2, 0]])
def test_invalid_vector(vector):
    with pytest.raises(ValueError):
        Space("tiny", 2).pack(vector)


def test_encoder_revisions_and_dimensions_are_independent():
    assert len({Space("A", 2).tag, Space("B", 2).tag, Space("B", 3).tag}) == 3

"""These tests use a real, dedicated Redis instance with Search support."""

import asyncio
import os
from dataclasses import replace

import pytest
from redis.asyncio import Redis

from cache_lab.scope import Context, Scope, make_scope
from cache_lab.store import Space, sandbox
from gateway.contracts import Chat, Message, Principal

URL = os.getenv("REDIS_URL")
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not URL, reason="Set REDIS_URL for Redis tests"),
]
USER = Principal(tenant="one", app="example", subject="same-name", authz_epoch=1)
CONTEXT = Context("demo", "demo-v1")
CHAT = Chat(model="demo", messages=[Message(role="user", content="Example?")])
VECTOR = [1.0, 0.0]


@pytest.fixture
async def index():
    async with Redis.from_url(URL, protocol=2, decode_responses=False, socket_timeout=3) as db:
        async with sandbox(db, Space("v1", 2)) as store:
            yield store


def labels(index, user=USER, context=CONTEXT):
    return make_scope(index.secret, user, CHAT, context)


@pytest.mark.parametrize(
    "update",
    [
        {"tenant": "other"},
        {"subject": "other"},
        {"app": "other"},
        {"authz_epoch": 2},
        {"model_revision": "demo-v2"},
    ],
)
async def test_prefilter_before_top_k_and_recheck_by_id(index, update):
    alice = labels(index)
    if "model_revision" in update:
        other = labels(index, context=replace(CONTEXT, **update))
    else:
        other = labels(index, USER.model_copy(update=update))
    foreign = await index.add_fixture(other, "near", "foreign answer", VECTOR)
    assert await index.nearest(alice, VECTOR, 1) == []
    assert await index.read_fixture(alice, foreign) is None
    own = await index.add_fixture(alice, "farther", "own answer", [0.8, 0.6])
    (match,) = await index.nearest(alice, VECTOR, 1)
    assert match.entry_id == own and match.similarity == pytest.approx(0.8)
    assert not hasattr(match, "answer")
    assert await index.read_fixture(alice, own) == "own answer"
    assert await index.read_fixture(other, own) is None


async def test_expiry_between_query_and_read(index):
    scope = labels(index)
    entry = await index.add_fixture(scope, "question", "answer", VECTOR, ttl_ms=300)
    assert (await index.nearest(scope, VECTOR))[0].entry_id == entry
    await asyncio.sleep(0.4)
    assert await index.read_fixture(scope, entry) is None
    assert await index.nearest(scope, VECTOR) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source", "unreviewed"),
        ("owner", "a" * 64),
        ("context", "b" * 64),
        ("expires_ms", "1"),
    ],
)
async def test_unusable_fields_after_lookup(index, field, value):
    scope = labels(index)
    entry = await index.add_fixture(scope, "question", "answer", VECTOR)
    (match,) = await index.nearest(scope, VECTOR)
    await index.db.hset(index._key(scope, entry), field, value)
    assert await index.read_fixture(scope, match.entry_id) is None
    assert await index.nearest(scope, VECTOR) == []


async def test_lab_is_disposable_and_index_is_independent(index):
    scope = labels(index)
    entry = await index.add_fixture(scope, "question", "answer", VECTOR)
    async with sandbox(index.db, Space("v2", 2)) as different:
        assert await different.nearest(scope, VECTOR) == []
        other = await different.add_fixture(scope, "new", "new answer", VECTOR)
        other_key = different._key(scope, other)
        assert await different.read_fixture(scope, entry) is None
        assert await index.read_fixture(scope, other) is None
    assert await index.db.exists(other_key) == 0
    assert await index.read_fixture(scope, entry) == "answer"


async def test_only_valid_tags_k_and_entry_ids(index):
    with pytest.raises(ValueError):
        await index.nearest(Scope("invalid", "arbitrary"), VECTOR)
    with pytest.raises(ValueError):
        await index.nearest(labels(index), VECTOR, 0)
    with pytest.raises(ValueError):
        await index.read_fixture(labels(index), "invalid")

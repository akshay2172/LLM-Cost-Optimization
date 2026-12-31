import asyncio
import os
from dataclasses import replace

import pytest
from redis.asyncio import Redis
from redis.asyncio.client import Pipeline

from cache_lab.lifecycle import Embedding, experiment
from cache_lab.scope import Scope
from cache_lab.store import Space, now_ms

URL = os.getenv("REDIS_URL")
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not URL, reason="Set REDIS_URL for Redis tests"),
]
BASE = Scope("1" * 64, "2" * 64)
OLD = Embedding(Space("A", 2), (1.0, 0.0))
NEW = Embedding(Space("B", 2), (0.0, 1.0))
SPACES = {"old": OLD.space, "new": NEW.space}


@pytest.fixture
async def lab():
    async with Redis.from_url(URL, protocol=2, decode_responses=False, socket_timeout=4) as db:
        async with experiment(db, SPACES) as x:
            yield x
        if x.keys:
            assert await db.exists(*x.keys) == 0


async def reviewed(lab, version, ttl=50000, expiry=None):
    return await lab.reviewed_fixture(
        version, "How many days?", "Thirty days.", ttl_ms=ttl, source_expires_ms=expiry
    )


async def test_migration_uses_original_deadline_and_separate_spaces(lab):
    v = await lab.begin(BASE)
    limit = now_ms() + 12000
    t = await reviewed(lab, v, expiry=limit)
    assert t.expires_ms == limit
    assert await lab.publish("old", t, OLD)
    assert await lab.candidates("new", v, NEW) == []
    assert await lab.publish("new", t, NEW)
    for slot in ("new", "old"):
        key = lab.indexes[slot]._key(v.partition, t.entry_id)
        assert await lab.db.pexpiretime(key) == limit
        assert await lab.inspect(slot, v, t.entry_id) == t


async def test_one_quarantine_covers_both_versions_and_delayed_reembedding(lab):
    v = await lab.begin(BASE)
    remove = await reviewed(lab, v)
    keep = await reviewed(lab, v)
    for slot, vec in [("old", OLD), ("new", NEW)]:
        assert await lab.publish(slot, remove, vec)
        assert await lab.publish(slot, keep, vec)
    assert await lab.quarantine(v, remove.entry_id)
    for slot, vec in [("new", NEW), ("old", OLD)]:
        assert not await lab.publish(slot, remove, vec)
        assert await lab.inspect(slot, v, remove.entry_id) is None
        (only,) = await lab.candidates(slot, v, vec)
        assert only.entry_id == keep.entry_id


async def test_invalidation_rejects_stale_search_reader_reviewer_and_writer(lab):
    v = await lab.begin(BASE)
    ticket = await reviewed(lab, v)
    assert await lab.publish("old", ticket, OLD)
    assert await lab.invalidate(BASE) == 1
    fresh = await lab.begin(BASE)
    assert v != fresh
    assert await reviewed(lab, v) is None
    for generation in (v, fresh):
        assert await lab.inspect("old", generation, ticket.entry_id) is None
        assert await lab.candidates("old", generation, OLD) == []
    assert not await lab.publish("new", ticket, NEW)
    assert await lab.publish("new", await reviewed(lab, fresh), NEW)


async def test_invalidation_between_watch_and_exec_aborts_publication(lab, monkeypatch):
    v = await lab.begin(BASE)
    ticket = await reviewed(lab, v)
    original = Pipeline.execute
    calls = []

    async def invalidate_first(p, *args, **kwargs):
        if p.watching:
            calls.append(True)
            await lab.invalidate(BASE)
        return await original(p, *args, **kwargs)

    monkeypatch.setattr(Pipeline, "execute", invalidate_first)
    assert not await lab.publish("old", ticket, OLD)
    assert calls == [True]
    assert not await lab.db.exists(lab.indexes["old"]._key(v.partition, ticket.entry_id))


@pytest.mark.parametrize("scope", [Scope("3" * 64, BASE.context), Scope(BASE.owner, "3" * 64)])
async def test_wrong_scope_cannot_retrieve_or_quarantine(lab, scope):
    mine = await lab.begin(BASE)
    other = await lab.begin(scope)
    t = await reviewed(lab, mine)
    assert await lab.publish("old", t, OLD)
    assert await lab.inspect("old", other, t.entry_id) is None
    assert not await lab.quarantine(other, t.entry_id)
    await lab.invalidate(scope)
    assert await lab.inspect("old", mine, t.entry_id) == t


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("answer", "Changed response"),
        ("question", "Changed question"),
        ("expires_ms", "9999999999999"),
        ("source", "untrusted"),
    ],
)
async def test_damaged_fixture_is_unavailable(lab, field, value):
    v = await lab.begin(BASE)
    t = await reviewed(lab, v)
    assert await lab.publish("old", t, OLD)
    await lab.db.hset(lab.indexes["old"]._key(v.partition, t.entry_id), field, value)
    assert await lab.inspect("old", v, t.entry_id) is None
    assert await lab.candidates("old", v, OLD) == []


async def test_changed_answer_or_deadline_cannot_be_republished(lab):
    v = await lab.begin(BASE)
    t = await reviewed(lab, v)
    assert not await lab.publish("old", replace(t, answer="Unapproved"), OLD)
    assert not await lab.publish("old", replace(t, expires_ms=t.expires_ms + 1), OLD)


async def test_wrong_encoder_rejected_even_at_same_dim(lab):
    t = await reviewed(lab, await lab.begin(BASE))
    with pytest.raises(ValueError, match="Wrong vector space"):
        await lab.publish("new", t, OLD)
    with pytest.raises(ValueError, match="Wrong vector space"):
        await lab.candidates("old", t.version, NEW)


async def test_expiration_is_final(lab):
    v = await lab.begin(BASE)
    assert await reviewed(lab, v, ttl=0) is None
    assert await reviewed(lab, v, expiry=now_ms() - 1) is None
    t = await reviewed(lab, v, ttl=350)
    assert await lab.publish("old", t, OLD)
    await asyncio.sleep(0.45)
    assert not await lab.publish("new", t, NEW)
    assert await lab.candidates("old", v, OLD) == []


async def test_capped_ttl_and_integer_deadlines(lab):
    v = await lab.begin(BASE)
    t = await reviewed(lab, v, ttl=1000000)
    assert 550000 < t.expires_ms - now_ms() <= 600000
    with pytest.raises(TypeError):
        await reviewed(lab, v, ttl=4.2)

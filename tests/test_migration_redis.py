"""Exercise the real Redis Search boundary on an isolated local database."""

import asyncio
import json
import os
from dataclasses import replace

import pytest
from redis.asyncio import Redis
from redis.asyncio.client import Pipeline

from cache_lab.lifecycle import Embedding
from cache_lab.scope import Scope
from cache_lab.store import Space, now_ms
from migration_lab.__main__ import MEASUREMENTS
from migration_lab.control import Blocked, Migration, Stale, rehearsal
from migration_lab.encoders import synthetic
from migration_lab.run import run_on

URL = os.getenv("REDIS_URL")
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not URL, reason="Set REDIS_URL for migration tests"),
]
A = Scope("a" * 64, "1" * 64)
B = Scope("b" * 64, "1" * 64)
C = Scope("a" * 64, "2" * 64)
OLD = Space("lab-model@revision1:mean:l2", 3)
NEW = Space("lab-model@revision2:mean:l2", 3)


@pytest.fixture
async def db():
    async with Redis.from_url(URL, protocol=2, decode_responses=False, socket_timeout=5) as client:
        yield client


@pytest.fixture
async def run(db):
    async with rehearsal(db, OLD, NEW) as x:
        yield x
    keys = x.lab.keys
    assert not await db.exists(*keys)
    existing = await db.execute_command("FT._LIST")
    assert all(i.name.encode() not in existing for i in x.lab.indexes.values())


async def batch(space, texts):
    return [synthetic(space, t) for t in texts]


async def add(run, q="private question", scope=A, ttl=90000, deadline=None):
    route = await run.snapshot()
    version = await run.lab.begin(scope)
    t = await run.lab.reviewed_fixture(
        version, q, "private answer", ttl_ms=ttl, source_expires_ms=deadline
    )
    ref = await run.seed(route, t, synthetic(run.spaces[route.active], q))
    return ref, t


async def ids(run, route, t, shadow=False):
    slot = route.standby if shadow else route.active
    hits = await run.candidates(
        route, t.version, synthetic(run.spaces[slot], t.question), shadow=shadow
    )
    return [x.entry_id for x in hits]


async def test_end_to_end_different_dimensions_and_inflight_reads(db):
    actual = await run_on(db)
    saved = json.loads((MEASUREMENTS / "migration-fixtures.json").read_text(encoding="utf-8"))
    assert actual == saved and actual["comparison"] is None
    assert [s["dimensions"] for s in saved["spaces"]] == [3, 5]


async def test_no_unverified_cutover_and_no_cross_query_at_equal_dimensions(run):
    route = await run.snapshot()
    with pytest.raises(Blocked):
        await run.switch_probe(route)
    ref, t = await add(run)
    assert await ids(run, route, t) == [t.entry_id] and not await ids(run, route, t, True)
    with pytest.raises(Blocked):
        await run.switch_probe(route)
    with pytest.raises(ValueError):
        await run.candidates(route, t.version, synthetic(NEW, t.question))
    with pytest.raises(ValueError):
        await run.candidates(route, t.version, synthetic(OLD, t.question), shadow=True)
    assert await run.snapshot() == route
    manifest = b" ".join(await run.db.hvals(run.key))
    assert t.question.encode() not in manifest and t.answer.encode() not in manifest
    assert not await run.db.exists(run._key("new", ref))


async def test_source_deadline_preserved_and_rollback_advances_revision(run):
    original = await run.snapshot()
    deadline = now_ms() + 30000
    ref, t = await add(run, deadline=deadline)
    sent = []

    async def embed(space, qs):
        sent.extend(qs)
        return await batch(space, qs)

    a = await run.backfill(original, embed)
    b = await run.backfill(original, embed)
    assert sent == [t.question] and a.written == b.current == 1 and b.embedded == 0
    assert all([await run.db.pexpiretime(run._key(s, ref)) == deadline for s in ("old", "new")])
    assert await run.lab.inspect("new", ref.version, t.entry_id) == t
    switched = await run.switch_probe(original)
    rolled = await run.switch_probe(switched)
    assert rolled.active == original.active and rolled.epoch == original.epoch + 2
    for stale in (original, switched):
        with pytest.raises(Stale):
            await run.switch_probe(stale)
        with pytest.raises(Stale):
            await run.backfill(stale, batch)
        with pytest.raises(Stale):
            await ids(run, stale, t)


async def test_interruption_after_batch_and_idempotent_resume_on_another_handle(run):
    route = await run.snapshot()
    for i in range(5):
        await add(run, f"fixture {i}")
    calls = 0

    async def faulty(space, texts):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TimeoutError
        return await batch(space, texts)

    with pytest.raises(TimeoutError):
        await run.backfill(route, faulty, batch_size=2)
    with pytest.raises(Blocked):
        await run.switch_probe(route)
    resumed = Migration(run.lab)
    stats = await resumed.backfill(route, batch, batch_size=2)
    assert (stats.current, stats.embedded, stats.written) == (2, 3, 3)
    assert (await run.switch_probe(route)).active == "new"


@pytest.mark.parametrize(
    "event", ["quarantine", "invalidate", "expiry", "eviction", "tamper", "shorter_ttl"]
)
async def test_change_during_embedding_does_not_restore_source(run, event):
    route = await run.snapshot()
    ref, t = await add(run, ttl=500 if event == "expiry" else 90000)
    source = run._key("old", ref)

    async def mutate(space, texts):
        if event == "quarantine":
            assert await run.lab.quarantine(t.version, t.entry_id)
        elif event == "invalidate":
            await run.lab.invalidate(A)
            assert await run.lab.begin(A) != ref.version
        elif event == "expiry":
            await asyncio.sleep(max(0, t.expires_ms - now_ms() + 30) / 1000)
        elif event == "eviction":
            await run.db.delete(source)
        elif event == "shorter_ttl":
            await run.db.pexpire(source, 5000)
        else:
            await run.db.hset(source, "answer", "altered")
        return await batch(space, texts)

    stats = await run.backfill(route, mutate)
    assert stats.written == 0 and stats.embedded == stats.unavailable + stats.withdrawn == 1
    assert not await run.db.exists(run._key("new", ref))
    assert not await ids(run, route, t)
    with pytest.raises(Blocked):
        await run.switch_probe(route)


@pytest.mark.parametrize(
    "event", ["answer", "vector", "space", "owner", "expiry", "ttl", "deleted"]
)
async def test_damaged_or_evicted_shadow_never_passes_and_cannot_be_silently_restored(run, event):
    route = await run.snapshot()
    ref, t = await add(run)
    await run.backfill(route, batch)
    key = run._key("new", ref)
    if event == "ttl":
        await run.db.persist(key)
    elif event == "deleted":
        await run.db.delete(key)
    else:
        field = "expires_ms" if event == "expiry" else event
        value = OLD.pack(synthetic(OLD, t.question).values) if field == "vector" else "wrong"
        await run.db.hset(key, field, value)
    assert not await ids(run, route, t, True)
    assert await ids(run, route, t) == [ref.entry_id]
    stats = await run.backfill(route, batch)
    assert stats.unavailable == 1 and stats.written == stats.embedded == 0
    with pytest.raises(Blocked):
        await run.switch_probe(route)
    assert await run.snapshot() == route


async def test_rollback_preserves_revocations_and_isolates_other_contexts(run):
    initial = await run.snapshot()
    first, one = await add(run)
    _, keep = await add(run, "scoped other")
    _, two = await add(run, scope=B)
    _, three = await add(run, scope=C)
    await run.backfill(initial, batch)
    next_route = await run.switch_probe(initial)
    assert await run.lab.quarantine(one.version, one.entry_id)
    await run.lab.invalidate(B)
    back = await run.switch_probe(next_route)
    assert await ids(run, back, one) == [keep.entry_id]
    assert await ids(run, back, two) == []
    assert await ids(run, back, three) == [three.entry_id]
    assert await run.db.exists(*(run._key(s, first) for s in run.spaces)) == 0
    counts = await run.backfill(back, batch)
    assert counts.withdrawn == 2 and counts.current == 2 and counts.embedded == 0
    assert await run._copy(back, one, synthetic(NEW, one.question)) == "withdrawn"


async def test_new_writes_during_backfill_and_after_cutover_need_catchup(run):
    route = await run.snapshot()
    await add(run)

    async def with_late_admission(space, texts):
        await add(run, "arrived mid-batch")
        return await batch(space, texts)

    assert (await run.backfill(route, with_late_admission)).written == 1
    with pytest.raises(Blocked):
        await run.switch_probe(route)
    assert (await run.backfill(route, batch)).written == 1
    switched = await run.switch_probe(route)
    _, fresh = await add(run, "arrived after switch")
    with pytest.raises(Blocked):
        await run.switch_probe(switched)
    stats = await run.backfill(switched, batch)
    assert stats.written == 1 and stats.current == 2
    restored = await run.switch_probe(switched)
    assert (await ids(run, restored, fresh))[0] == fresh.entry_id


@pytest.mark.parametrize("step", ["backfill", "switch", "read"])
async def test_revocation_at_transaction_boundary(run, monkeypatch, step):
    route = await run.snapshot()
    ref, t = await add(run)
    if step != "backfill":
        await run.backfill(route, batch)
    execute = Pipeline.execute
    edits = []

    async def race(p, *args, **kwargs):
        if p.watching and not edits:
            edits.append(True)
            await run.lab.invalidate(A)
        return await execute(p, *args, **kwargs)

    monkeypatch.setattr(Pipeline, "execute", race)
    if step == "backfill":
        assert (await run.backfill(route, batch)).conflicts == 1
        assert not await run.db.exists(run._key("new", ref))
    elif step == "switch":
        with pytest.raises(Stale):
            await run.switch_probe(route)
    else:
        with pytest.raises(Stale):
            await ids(run, route, t)
    assert edits and await run.snapshot() == route and not await ids(run, route, t)


async def test_competing_operators_cannot_both_promote(run):
    initial = await run.snapshot()
    await add(run)
    await run.backfill(initial, batch)
    other = Migration(run.lab)
    outcomes = await asyncio.gather(
        run.switch_probe(initial), other.switch_probe(initial), return_exceptions=True
    )
    assert sum(isinstance(v, Stale) for v in outcomes) == 1
    assert outcomes.count(await run.snapshot()) == 1
    assert (await run.snapshot()).epoch == 2


async def test_probe_stops_after_two_superseded_reads(run):
    route = await run.snapshot()
    _, t = await add(run)
    await run.backfill(route, batch)
    spaces = []

    async def flap(space, texts):
        spaces.append(space)
        await run.switch_probe(await run.snapshot())
        return await batch(space, texts)

    with pytest.raises(Stale):
        await run.probe(t.version, t.question, flap)
    assert spaces == [OLD, NEW]


@pytest.mark.parametrize("kind", ["bad_space", "nan", "dimension", "short", "long"])
async def test_invalid_batch_rejected_before_first_write(run, kind):
    route = await run.snapshot()
    await add(run)
    await add(run, "another")

    async def invalid(space, texts):
        vectors = await batch(space, texts)
        if kind == "bad_space":
            vectors[1] = replace(vectors[1], space=OLD)
        if kind == "nan":
            vectors[1] = Embedding(NEW, (0.0, 1.0, float("nan")))
        if kind == "dimension":
            vectors[1] = Embedding(NEW, (1.0, 0.0))
        if kind == "short":
            vectors.pop()
        if kind == "long":
            vectors.append(vectors[0])
        return vectors

    with pytest.raises(ValueError):
        await run.backfill(route, invalid)
    assert (await run.backfill(route, batch)).written == 2


@pytest.mark.parametrize("event", ["missing", "version", "ref", "count"])
async def test_control_data_loss_blocks_default_routing(run, event):
    route = await run.snapshot()
    ref, t = await add(run)
    await run.backfill(route, batch)
    if event == "missing":
        await run.db.delete(run.key)
    elif event == "version":
        await run.db.hset(run.key, "new", OLD.tag)
    elif event == "ref":
        await run.db.hdel(run.key, "ref:" + ref.entry_id)
    else:
        await run.db.hset(run.key, "count", "-1")
    with pytest.raises(Blocked):
        await run.switch_probe(route)
    with pytest.raises(Blocked):
        await run.probe(t.version, t.question, batch)


async def test_manifest_cannot_be_seeded_with_revoked_modified_or_duplicate_approval(run):
    route = await run.snapshot()
    _, t = await add(run)
    with pytest.raises(Blocked):
        await run.seed(route, t, synthetic(OLD, t.question))
    review = await run.lab.reviewed_fixture(t.version, "other", "approved", ttl_ms=60000)
    with pytest.raises(Blocked):
        await run.seed(route, replace(review, answer="forged"), synthetic(OLD, review.question))
    await run.lab.quarantine(t.version, review.entry_id)
    with pytest.raises(Blocked):
        await run.seed(route, review, synthetic(OLD, review.question))
    assert (await run.backfill(route, batch)).scanned == 1


async def test_rollback_does_not_restore_an_evicted_primary(run):
    route = await run.snapshot()
    ref, t = await add(run)
    await run.backfill(route, batch)
    moved = await run.switch_probe(route)
    await run.db.delete(run._key("new", ref))
    assert not await ids(run, moved, t)
    assert not await ids(run, moved, t, True)
    with pytest.raises(Blocked):
        await run.switch_probe(moved)
    assert await run.snapshot() == moved


async def test_superseded_result_after_knn_forces_reencode_in_current_space(run, monkeypatch):
    route = await run.snapshot()
    ref, t = await add(run)
    await run.backfill(route, batch)
    spaces = []

    async def capture(space, texts):
        spaces.append(space)
        return await batch(space, texts)

    original = run.lab.indexes["old"].nearest

    async def after_query(*args, **kwargs):
        hits = await original(*args, **kwargs)
        await run.switch_probe(route)
        return hits

    monkeypatch.setattr(run.lab.indexes["old"], "nearest", after_query)
    after, hits = await run.probe(t.version, t.question, capture)
    assert spaces == [OLD, NEW] and after.epoch == 2 and hits[0].entry_id == ref.entry_id


async def test_different_experiment_cannot_supply_control_handle(db, run):
    old = await run.snapshot()
    async with rehearsal(db, OLD, NEW) as second:
        assert old.run != (await second.snapshot()).run
        with pytest.raises(Stale):
            await second.backfill(old, batch)


async def test_empty_index_or_index_lag_prevents_promotion(run, monkeypatch):
    route = await run.snapshot()
    _, t = await add(run)
    await run.backfill(route, batch)

    async def pending(*args):
        return False

    monkeypatch.setattr(run, "_searchable", pending)
    with pytest.raises(Blocked, match="index"):
        await run.switch_probe(route)
    assert await ids(run, route, t) == [t.entry_id]


async def test_insertion_between_check_and_switch_invalidates_verified_snapshot(run, monkeypatch):
    route = await run.snapshot()
    await add(run)
    await run.backfill(route, batch)
    execute = Pipeline.execute
    edits = []

    async def race(p, *args, **kwargs):
        if p.watching and not edits:
            edits.append(True)
            await add(run, "a second approved record")
        return await execute(p, *args, **kwargs)

    monkeypatch.setattr(Pipeline, "execute", race)
    with pytest.raises(Stale):
        await run.switch_probe(route)
    assert await run.snapshot() == route
    assert (await run.backfill(route, batch)).written == 1
    assert (await run.switch_probe(route)).epoch == 2

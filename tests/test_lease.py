import asyncio
import os
import secrets
from uuid import uuid4

import pytest

from latency_lab.flight import Deadline, LostLease, Unavailable
from latency_lab.lease import Lease, connection
from latency_lab.service import ALICE, BOB, CONTEXT, Job, Stub, Worker, fixture
from latency_lab.workers import run_pair

URL = os.getenv("REDIS_URL")
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not URL, reason="Set REDIS_URL for lease tests"),
]


@pytest.fixture
async def db():
    async with connection(URL) as client:
        yield client


async def wait_join(coordinator):
    async with asyncio.timeout(1):
        while not coordinator.joins:
            await asyncio.sleep(0.001)


async def test_acquire_check_fence_before_release_or_publish(db):
    lease = Lease(db, ttl_ms=2000)
    key, owner, other = secrets.token_hex(32), secrets.token_hex(16), secrets.token_hex(16)
    assert await lease.claim(key, owner) == owner
    assert await lease.claim(key, other) == owner
    lock, receipt = lease.keys(key, owner)
    with pytest.raises(LostLease):
        await lease.finish(key, other, uuid4())
    assert await db.get(lock) == owner.encode()
    assert not await db.exists(receipt)
    result = uuid4()
    await lease.finish(key, owner, result)
    assert await db.get(receipt) == result.hex.encode()
    assert 0 < await db.pttl(receipt) <= lease.receipt_ms
    assert not await db.exists(lock)
    assert await lease.claim(key, other) == other
    # The old waiter still receives the old handoff, never the new flight's receipt.
    assert await lease._wait(key, owner) == result
    await lease.finish(key, other, uuid4())


async def test_old_owner_cannot_publish_after_lease_expiry(db):
    key = secrets.token_hex(32)
    old = Lease(db, ttl_ms=60, wait_ms=400, poll_ms=3)
    replacement = Lease(db, ttl_ms=1000)
    token = secrets.token_hex(16)
    assert await old.claim(key, token) == token
    stub = Stub(1)
    actual = await replacement.run(key, stub)
    assert replacement.takeovers == 1 and stub.calls == 1
    with pytest.raises(LostLease):
        await old.finish(key, token, uuid4())
    assert not await db.exists(old.keys(key, token)[1])
    assert actual


async def test_expired_writer_cannot_remove_new_owner(db):
    key = secrets.token_hex(32)
    owner = secrets.token_hex(16)
    other = secrets.token_hex(16)
    lease = Lease(db)
    await lease.claim(key, owner)
    lock, _ = lease.keys(key, owner)
    await db.pexpire(lock, 0)
    assert await lease.claim(key, other) == other
    with pytest.raises(LostLease):
        await lease.finish(key, owner, None)
    assert await db.get(lock) == other.encode()
    await lease.finish(key, other, uuid4())


async def test_remote_failure_marker_distributes_no_private_details(db):
    key = secrets.token_hex(32)
    a, b = Lease(db), Lease(db)
    ready, release = asyncio.Event(), asyncio.Event()

    async def fail():
        ready.set()
        await release.wait()
        raise RuntimeError("sensitive failure")

    owner = asyncio.create_task(a.run(key, fail))
    await ready.wait()
    token = (await db.get(a.keys(key)[0])).decode()
    stub = Stub(1)
    waiter = asyncio.create_task(b.run(key, stub))
    await wait_join(b)
    release.set()
    with pytest.raises(RuntimeError):
        await owner
    with pytest.raises(Unavailable) as err:
        await waiter
    assert "sensitive" not in str(err.value)
    assert await db.get(a.keys(key, token)[1]) == b"failed" and not stub.calls
    assert await b.run(key, stub) and stub.calls == 1


async def test_follower_deadline_does_not_start_a_second_call(db):
    lease = Lease(db, wait_ms=50, poll_ms=3, ttl_ms=1000)
    key, owner = secrets.token_hex(32), secrets.token_hex(16)
    await lease.claim(key, owner)
    stub = Stub()
    with pytest.raises(Deadline):
        await lease.run(key, stub)
    assert stub.calls == 0
    await lease.finish(key, owner, uuid4())


async def test_two_worker_clients_join_only_their_own_scope(db):
    async with connection(URL) as other:
        secret = secrets.token_bytes(32)
        gate = asyncio.Event()
        left = Worker(secret, Stub(1, gate.wait), lease=Lease(db))
        right = Worker(secret, Stub(1, gate.wait), lease=Lease(other))

        def request(user):
            return Job(user, fixture(1), CONTEXT, True)

        tasks = [
            asyncio.create_task(w.request(request(p))) for w in (left, right) for p in (ALICE, BOB)
        ]
        try:
            async with asyncio.timeout(1):
                while left.lease.joins + right.lease.joins < 2:
                    await asyncio.sleep(0.002)
        finally:
            gate.set()
        a, b, c, d = await asyncio.gather(*tasks)
        assert a == c and b == d and a != b
        assert left.stub.calls + right.stub.calls == 2


async def test_bad_control_data_denies_generation(db):
    lease = Lease(db)
    key = secrets.token_hex(32)
    await db.set(lease.keys(key)[0], "malformed", px=400)
    stub = Stub()
    with pytest.raises(Unavailable):
        await lease.run(key, stub)
    assert stub.calls == 0


async def test_actual_processes_and_terminated_owner():
    healthy = await asyncio.to_thread(run_pair, URL)
    assert healthy["completed"] == 100 and healthy["provider_starts"] == 1
    crash = await asyncio.to_thread(run_pair, URL, crash=True)
    assert crash["completed"] == 1 and crash["provider_starts"] == 2 and crash["takeovers"] == 1


async def test_redis_benchmark_has_full_accounting():
    from latency_lab.benchmark import experiment
    from latency_lab.results import validate

    result = await experiment(
        URL, samples=12, concurrency=2, workers=2, delay_ms=1, budget_ms=500, deferred=True
    )
    validate(result)
    assert result["arms"]["slow"]["probe"]["timeout"] == 12
    assert result["arms"]["probe"]["probe"]["searched"] == 12
    assert result["bursts"]["one_probe"]["probe"]["checks"] == 1
    assert result["bursts"]["one_probe"]["calls"] == 1

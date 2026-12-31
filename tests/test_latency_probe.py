import asyncio
import secrets
import threading
from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError

from latency_lab.benchmark import burst
from latency_lab.flight import Unavailable
from latency_lab.lease import Lease
from latency_lab.probe import EncoderPool, MiniLM, Saturated, Shadow, Synthetic
from latency_lab.service import ALICE, CONTEXT, Job, Stub, Worker, fixture

pytestmark = pytest.mark.anyio
job = Job(ALICE, fixture(1), CONTEXT, True)


class Index:
    name = "test"
    space = Synthetic.space

    def __init__(self, marker=None):
        self.db = self
        self.marker = marker
        self.searches = 0

    async def get(self, key):
        if isinstance(self.marker, Exception):
            raise self.marker
        return self.marker

    async def nearest(self, scope, vector, k):
        self.searches += 1
        self.space.pack(vector)
        return ["one", "two", "three"]

    async def eval(self, *args):
        raise ConnectionError("test outage")


async def test_thread_timeout_does_not_free_capacity_early():
    gate = threading.Event()
    entered = threading.Event()

    def slow(text):
        entered.set()
        gate.wait(3)
        return Synthetic()(text)

    pool = EncoderPool(slow, 1)
    try:
        running = asyncio.create_task(pool.run("k"))
        assert await asyncio.to_thread(entered.wait, 1)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        with pytest.raises(Saturated):
            await pool.run("other")
        shadow = Shadow(Index(), pool)
        worker = Worker(secrets.token_bytes(32), Stub(1), shadow=shadow)
        assert await worker.request(job)
        assert shadow.counts["saturated"] == worker.stub.calls == 1
        gate.set()
        async with asyncio.timeout(2):
            while True:
                try:
                    assert await pool.run("next")
                    break
                except Saturated:
                    await asyncio.sleep(0.001)
    finally:
        gate.set()
        await pool.close()


@pytest.mark.parametrize(
    ("marker", "slow", "outcome"),
    [
        (b"fixture", False, "marker"),
        (None, True, "timeout"),
        (ConnectionError("offline"), False, "redis_error"),
        (None, False, "searched"),
    ],
)
async def test_optional_search_does_not_block_generation(marker, slow, outcome):
    pool = EncoderPool(Synthetic())
    index = Index(marker)
    shadow = Shadow(index, pool, budget_ms=5 if slow else 500, delay_ms=100 if slow else 0)
    worker = Worker(secrets.token_bytes(32), Stub(1), shadow=shadow)
    try:
        assert await worker.request(job)
        assert shadow.counts[outcome] == worker.stub.calls == 1
        assert shadow.counts["embedding_attempts"] == index.searches == int(outcome == "searched")
    finally:
        await pool.close()


async def test_distributed_coordination_failure_is_distinct_from_a_probe_error():
    worker = Worker(secrets.token_bytes(32), Stub(0), lease=Lease(Index()))
    with pytest.raises(Unavailable):
        await worker.request(job)
    assert worker.stub.calls == 0


async def test_probe_once_even_when_many_identical_misses():
    pool = EncoderPool(Synthetic())
    shadow = Shadow(Index(), pool, budget_ms=500)
    try:
        result = await burst(True, shadow=shadow)
        assert result["calls"] == shadow.counts["embedding_attempts"] == shadow.index.searches == 1
    finally:
        await pool.close()


async def test_inference_failure_preserves_next_slot():
    def broken(text):
        raise RuntimeError("bad model")

    pool = EncoderPool(broken, 1)
    shadow = Shadow(Index(), pool, budget_ms=500)
    try:
        for _ in range(2):
            assert await shadow.check("key", None, "hello") == "encoder_or_data_error"
    finally:
        await pool.close()


async def test_different_encoder_spaces_are_distinct():
    pool = EncoderPool(Synthetic())
    worker = Worker(secrets.token_bytes(32), Stub(), shadow=Shadow(Index(), pool))
    orig = worker.identify(job)
    worker.shadow.index.space = MiniLM.space
    assert worker.identify(job) != orig
    await pool.close()


async def test_reject_other_weights_before_loading_runtime(tmp_path):
    (tmp_path / "model.safetensors").write_bytes(b"other")
    with pytest.raises(ValueError, match="checkpoint"):
        MiniLM(tmp_path)


async def test_redis_coordination_command_is_bounded():
    async def hang(*args):
        await asyncio.Event().wait()

    session = Lease(SimpleNamespace(eval=hang), command_ms=5)
    stub = Stub()
    with pytest.raises(Unavailable):
        await session.run("a" * 64, stub)
    assert stub.calls == 0


async def test_background_skips_excess_and_never_delays_dispatch():
    from latency_lab.probe import DeferredShadow

    index = Index()
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused_get(key):
        entered.set()
        await release.wait()

    index.get = paused_get
    pool = EncoderPool(Synthetic(), workers=1)
    shadow = DeferredShadow(index, pool, max_tasks=1, budget_ms=1000)
    worker = Worker(secrets.token_bytes(32), Stub(1), shadow=shadow)
    try:
        async with asyncio.timeout(0.5):
            first = await worker.request(job)
            await entered.wait()
            second = await worker.request(job)
            assert first != second and len(shadow.active) == 1
            assert shadow.counts["saturated"] == 1 and index.searches == 0
        release.set()
        await shadow.drain()
        assert not shadow.active
        assert shadow.counts["checks"] == 2 and shadow.counts["searched"] == 1
    finally:
        release.set()
        await shadow.drain()
        await pool.close()

import asyncio
import secrets
from dataclasses import replace
from uuid import uuid4

import pytest

from cache_lab.scope import Document
from gateway.contracts import Message
from latency_lab.benchmark import burst, experiment, percentiles
from latency_lab.flight import Capacity, Deadline, SingleFlight, Unavailable
from latency_lab.service import ALICE, BOB, CONTEXT, Job, Stub, Worker, client, fixture

pytestmark = pytest.mark.anyio
job = Job(ALICE, fixture(23), CONTEXT, True)


def make(**kwargs):
    return Worker(secrets.token_bytes(32), Stub(2), **kwargs)


def question(value):
    return replace(
        job,
        chat=job.chat.model_copy(
            update={"messages": [job.chat.messages[0], Message(role="user", content=value)]}
        ),
    )


@pytest.mark.parametrize(
    "other",
    [
        replace(job, principal=BOB),
        *(
            replace(job, principal=ALICE.model_copy(update=values))
            for values in ({"app": "other"}, {"tenant": "second"}, {"authz_epoch": 2})
        ),
        *(
            replace(job, context=replace(CONTEXT, **values))
            for values in (
                {"model_revision": "v2"},
                {"provider": "other"},
                {"locale": "fr"},
                {"policy_version": "new"},
                {"template_version": "new"},
                {"documents": (Document("id", "v1", "digest"),)},
            )
        ),
        replace(job, chat=job.chat.model_copy(update={"max_tokens": 1})),
        replace(job, chat=job.chat.model_copy(update={"model": "other"})),
        replace(
            job,
            chat=job.chat.model_copy(
                update={"messages": [Message(role="system", content="new"), job.chat.messages[-1]]}
            ),
        ),
        replace(
            job,
            chat=job.chat.model_copy(
                update={
                    "messages": [
                        job.chat.messages[0],
                        Message(role="user", content="earlier"),
                        Message(role="assistant", content="prior"),
                        job.chat.messages[-1],
                    ]
                }
            ),
        ),
        question(fixture(23).question + " "),
        replace(job, chat=fixture(24)),
    ],
)
async def test_no_sharing_between_scopes(other):
    worker = make()
    assert worker.identify(job)[1] != worker.identify(other)[1]
    a, b = await asyncio.gather(worker.request(job), worker.request(other))
    assert a != b and worker.stub.calls == 2


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Keep it", "Do not keep it"),
        ("Return one", "Return all"),
        ("$10", "$100"),
        ("A", "a"),
        ("café", "cafe\u0301"),
    ],
)
async def test_never_coalesce_similar_wording(a, b):
    worker = make()
    assert worker.identify(question(a))[1] != worker.identify(question(b))[1]


async def test_burst_and_fresh_arrival():
    one = await burst(True)
    assert one == {
        "requests": 100,
        "request_ids": 100,
        "receipts": 1,
        "calls": 1,
        "local_followers": 99,
    }
    assert (await burst(False))["calls"] == 100
    worker = make()
    first = await worker.request(job)
    second = await worker.request(job)
    assert first != second
    assert worker.stub.calls == 2 and not worker.local.active


async def test_no_sharing_without_explicit_eligibility():
    worker = make()
    for change in [
        replace(job, replay_safe=False),
        replace(job, chat=job.chat.model_copy(update={"temperature": 0.1})),
        replace(job, chat=job.chat.model_copy(update={"temperature": None})),
    ]:
        a, b = await asyncio.gather(worker.request(change), worker.request(change))
        assert a != b
    assert not worker.local.leaders
    with pytest.raises(ValueError):
        await worker.request(replace(job, chat=job.chat.model_copy(update={"stream": True})))


async def test_cancel_first_and_timeout_other_caller_without_cancelling_work():
    sf = SingleFlight()
    start, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def work():
        calls.append(1)
        start.set()
        await finish.wait()
        return uuid4()

    first = asyncio.create_task(sf.run("k", work))
    await start.wait()
    other = asyncio.create_task(sf.run("k", work))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(Deadline):
        await sf.run("k", work, wait_s=0.005)
    assert not sf.active["k"].task.done()
    finish.set()
    assert await other
    assert len(calls) == 1 and not sf.active


async def test_capacity_rejects_without_spawning_extra_calls():
    sf = SingleFlight(keys=1, callers=1)
    gate = asyncio.Event()
    first = asyncio.create_task(sf.run("x", gate.wait))
    await asyncio.sleep(0)
    for k in ("x", "y"):
        with pytest.raises(Capacity):
            await sf.run(k, gate.wait)
    assert sf.leaders == 1
    await sf.close()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not sf.active
    with pytest.raises(Unavailable):
        await sf.run("z", gate.wait)


async def test_shared_failure_not_retried_and_new_caller_can_succeed():
    sf = SingleFlight()
    attempts = []

    async def fail():
        attempts.append(1)
        await asyncio.sleep(0)
        raise Unavailable("unavailable")

    results = await asyncio.gather(*(sf.run("k", fail) for _ in range(20)), return_exceptions=True)
    assert all(isinstance(r, Unavailable) for r in results)
    assert len(attempts) == 1 and not sf.active
    assert await sf.run("k", Stub(0))


async def test_leader_deadline_removes_key_even_after_disconnect():
    sf = SingleFlight(work_s=0.02)
    with pytest.raises(Deadline):
        await sf.run("key", asyncio.Event().wait)
    assert not sf.active


async def test_lab_authentication_precedes_work():
    worker = make()
    async with client(worker) as http:
        assert (
            await http.post("/fixture/8", headers={"Authorization": "Bearer another"})
        ).status_code == 401
        assert (await http.post("/fixture/-1")).status_code == 400
        assert not worker.stub.calls


async def test_local_benchmark_uses_distinct_queries_and_nearest_rank():
    d = await experiment(samples=10, concurrency=2, delay_ms=1)
    for arm in d["arms"].values():
        assert arm["requests"] == arm["calls"] == len(arm["samples_ms"]) == 10
        assert percentiles(arm["samples_ms"]) == arm["latency_ms"]
    assert percentiles(range(100, 0, -1)) == dict(p50=50, p95=95, p99=99)
    with pytest.raises(ValueError):
        percentiles([])


async def test_stored_benchmark_percentiles_recompute():
    from latency_lab.results import read, validate

    for name in ("misses", "pressure", "background"):
        results = validate(read(name + ".json"))
        results["arms"]["direct"]["latency_ms"]["p99"] += 1
        with pytest.raises(ValueError):
            validate(results)

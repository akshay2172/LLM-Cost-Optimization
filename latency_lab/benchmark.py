"""Counterbalanced closed-loop miss experiment and synchronized in-process bursts."""

import asyncio
import math
import platform
import random
import secrets
import time
from contextlib import AsyncExitStack
from importlib.metadata import version

from cache_lab.scope import make_scope
from cache_lab.store import sandbox

from .lease import Lease, connection
from .probe import DeferredShadow, EncoderPool, MiniLM, Shadow, Synthetic
from .service import ALICE, CONTEXT, Stub, Worker, client, fixture


def percentiles(samples):
    ordered = sorted(samples)
    if not ordered:
        raise ValueError("Need at least one sample")
    return {f"p{q}": round(ordered[math.ceil(q * len(ordered) / 100) - 1], 3) for q in (50, 95, 99)}


async def fetch(http, i):
    started = time.perf_counter()
    response = await http.post(f"/fixture/{i}")
    elapsed = (time.perf_counter() - started) * 1000
    response.raise_for_status()
    body = response.json()
    return body["request"], body["receipt"], round(elapsed, 6)


def burst_summary(rows, dispatches):
    distinct = len({row[0] for row in rows})
    receipts = len({row[1] for row in rows})
    if distinct != len(rows) or receipts != dispatches:
        raise RuntimeError("Unaccounted dispatch or mismatched request IDs")
    return {
        "requests": len(rows),
        "request_ids": distinct,
        "receipts": receipts,
        "calls": dispatches,
    }


async def burst(shared, n=100, *, shadow=None, secret=None):
    # Hold until all requests reach a dispatch or a shared flight. No race with a timer.
    ready = asyncio.Event()
    stub = Stub(ms=1, gate=ready.wait)
    worker = Worker(secret or secrets.token_bytes(32), stub, shared=shared, shadow=shadow)
    async with client(worker) as http:
        group = asyncio.gather(*(fetch(http, 777) for _ in range(n)))
        try:
            async with asyncio.timeout(2):
                while stub.calls + worker.local.followers < n:
                    if group.done():
                        await group
                        raise RuntimeError("Burst ended before overlap")
                    await asyncio.sleep(0.001)
        finally:
            ready.set()
        rows = await group
    return burst_summary(rows, stub.calls) | {"local_followers": worker.local.followers}


async def batch(http, start, n, concurrency):
    async def lane(offset):
        return [await fetch(http, i) for i in range(start + offset, start + n, concurrency)]

    return [
        row
        for lane_rows in await asyncio.gather(*(lane(j) for j in range(concurrency)))
        for row in lane_rows
    ]


async def experiment(
    url=None,
    model_dir=None,
    *,
    samples=400,
    concurrency=2,
    workers=2,
    delay_ms=20,
    budget_ms=25,
    deferred=False,
):
    if not (
        10 <= samples <= 5000
        and 1 <= concurrency <= 32
        and 1 <= workers <= 16
        and 0 <= delay_ms <= 200
        and 1 <= budget_ms <= 500
    ):
        raise ValueError("Invalid benchmark parameters")
    if deferred and not url:
        raise ValueError("Deferred comparison needs Redis")
    if model_dir and not url:
        raise ValueError("The MiniLM run requires Redis")
    secret = secrets.token_bytes(32)
    meta = {
        "python": platform.python_version(),
        "platform": platform.system(),
        "machine": platform.machine(),
        "fastapi": version("fastapi"),
        "httpx": version("httpx"),
        "samples_per_arm": samples,
        "concurrency": concurrency,
        "stub_ms": delay_ms,
        "transport": "in-process ASGI",
        "percentile": "nearest rank",
        "ordering_seed": 41,
    }
    config = {"direct": dict(shared=False), "local": dict(shared=True)}
    bursts = {"independent": await burst(False), "singleflight": await burst(True)}
    async with AsyncExitStack() as stack:
        if url:
            db = await stack.enter_async_context(connection(url, connections=48))
            control = await stack.enter_async_context(connection(url, connections=48))
            await control.ping()
            encoder = MiniLM(model_dir) if model_dir else Synthetic()
            pool = EncoderPool(encoder, workers)
            stack.push_async_callback(pool.close)
            idx = await stack.enter_async_context(sandbox(db, encoder.space))
            scope = make_scope(secret, ALICE, fixture(0), CONTEXT)
            corpus = 128
            for i in range(corpus):
                text = fixture(i + 100_000).question
                await idx.add_fixture(scope, text, "Synthetic fixture", await pool.run(text))
            if len(await idx.nearest(scope, await pool.run(fixture(0).question))) != 3:
                raise RuntimeError("Search did not return the expected setup fixtures")

            def shadow():
                return Shadow(idx, pool, budget_ms=budget_ms)

            config.update(
                {
                    "probe": dict(shared=True, shadow=shadow()),
                    "distributed": dict(shared=True, shadow=shadow(), lease=Lease(control)),
                    "slow": dict(shared=True, shadow=Shadow(idx, pool, budget_ms=8, delay_ms=60)),
                }
            )
            meta.update(
                {
                    "encoder": encoder.space.version,
                    "dimensions": encoder.space.dim,
                    "workers": workers,
                    "redis": (await db.info("server"))["redis_version"],
                    "redis_py": version("redis"),
                    "index": "FLAT cosine",
                    "corpus": corpus,
                    "probe_budget_ms": budget_ms,
                    "injected_delay_ms": 60,
                    "slow_budget_ms": 8,
                }
            )
            if deferred:
                side = DeferredShadow(idx, pool, max_tasks=workers, budget_ms=budget_ms)
                config["deferred"] = dict(shared=True, shadow=side)
                stack.push_async_callback(side.drain)
                meta["background_cap"] = workers
            if model_dir:
                meta["runtime"] = {
                    k: version(k)
                    for k in ("torch", "sentence-transformers", "transformers", "numpy")
                }
            flight_probe = shadow()
            bursts["one_probe"] = await burst(True, shadow=flight_probe, secret=secret)
            bursts["one_probe"]["probe"] = dict(flight_probe.counts)

        clients = {}
        for name, options in config.items():
            obj = Worker(secret, Stub(delay_ms), **options)
            http = await stack.enter_async_context(client(obj))
            await batch(http, 80_000, concurrency * 2, concurrency)
            if isinstance(obj.shadow, DeferredShadow):
                await obj.shadow.drain()
            obj.stub.calls = 0
            obj.local.leaders = obj.local.followers = 0
            if obj.shadow:
                obj.shadow.counts.clear()
                obj.shadow.elapsed_ms.clear()
            clients[name] = (obj, http)

        results = {k: [] for k in clients}
        rng = random.Random(41)
        order = []
        block = max(concurrency, math.ceil(samples / 10))
        for start in range(0, samples, block):
            names = list(clients)
            rng.shuffle(names)
            order.append(names)
            for name in names:
                rows = await batch(
                    clients[name][1], start, min(block, samples - start), concurrency
                )
                results[name].extend(rows)
                # Drain between blocks, outside the measured client requests.
                active_probe = clients[name][0].shadow
                if isinstance(active_probe, DeferredShadow):
                    await active_probe.drain()

        arms = {}
        for name, (obj, _) in clients.items():
            rows = results[name]
            if (
                len(rows) != samples
                or obj.stub.calls != samples
                or len({v[1] for v in rows}) != samples
            ):
                raise RuntimeError("A forced miss was lost or shared")
            times = [r[2] for r in rows]
            arm = {
                "requests": len(rows),
                "calls": obj.stub.calls,
                "latency_ms": percentiles(times),
                "samples_ms": times,
            }
            if obj.shadow:
                arm["probe"] = dict(obj.shadow.counts)
                arm["probe_ms"] = percentiles(obj.shadow.elapsed_ms)
            arms[name] = arm
    return {"settings": meta, "bursts": bursts, "arms": arms, "block_order": order}


def display(result):
    print("ASGI latency in milliseconds, including a timed upstream stub")
    print("mode            calls      p50      p95      p99   search   timeout   full-pool")
    for name, arm in result["arms"].items():
        p = arm["latency_ms"]
        counts = arm.get("probe", {})
        print(
            f"{name:14} {arm['calls']:6} {p['p50']:8.2f} {p['p95']:8.2f} {p['p99']:8.2f}"
            f" {counts.get('searched', 0):8} {counts.get('timeout', 0):9} {counts.get('saturated', 0):11}"
        )
    for name, b in result["bursts"].items():
        print(f"{name}: {b['requests']} simultaneous requests, {b['calls']} dispatches")
    if "probe" in result["arms"]:
        print("Probe outcomes:", result["arms"]["probe"]["probe"])

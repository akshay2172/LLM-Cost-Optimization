"""Two OS processes, separate FastAPI apps and pools. One shared disposable Redis primary."""

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import secrets
import time
from pathlib import Path

from .benchmark import fetch
from .lease import Lease, connection
from .service import Stub, Worker, client


async def _serve(url, secret, count, lease_ms, pipe, start, release):
    async def gate():
        while not release.is_set():
            await asyncio.sleep(0.002)

    async with connection(url) as db:
        await db.ping()
        stub = Stub(ms=5, gate=gate)
        lease = Lease(db, ttl_ms=lease_ms, command_ms=300)
        worker = Worker(secret, stub, lease=lease)
        async with client(worker) as http:
            pipe.send(("ready",))
            if not await asyncio.to_thread(start.wait, 15):
                raise RuntimeError("No start signal")
            group = asyncio.gather(*(fetch(http, 11) for _ in range(count)))
            try:
                async with asyncio.timeout(2.5):
                    while worker.local.followers != count - 1 or not (stub.calls or lease.joins):
                        if group.done():
                            await group
                            raise RuntimeError("The burst did not overlap")
                        await asyncio.sleep(0.001)
                pipe.send(("entered", stub.calls, lease.joins))
                rows = await group
                pipe.send(("done", stub.calls, lease.takeovers, [(r[0], r[1]) for r in rows]))
            finally:
                if not group.done():
                    group.cancel()
                    await asyncio.gather(group, return_exceptions=True)


def _process(*args):
    asyncio.run(_serve(*args))


def _receive(pipe, expected):
    if not pipe.poll(20):
        raise RuntimeError("Worker timed out")
    kind, *rest = pipe.recv()
    if kind != expected:
        raise RuntimeError("Bad worker event")
    return rest


def run_pair(url, *, crash=False):
    """Terminate only the newly spawned synthetic owner, never an existing server."""
    ctx = mp.get_context("spawn")
    secret = secrets.token_bytes(32)
    # In the failure drill, dispatch a single request on each side.
    per_worker = 1 if crash else 50
    ttl_ms = 800 if crash else 2000
    starts = [ctx.Event() for _ in range(2)]
    release = ctx.Event()
    pipes = []
    children = []
    try:
        for start in starts:
            reader, writer = ctx.Pipe(duplex=False)
            p = ctx.Process(
                target=_process, args=(url, secret, per_worker, ttl_ms, writer, start, release)
            )
            p.start()
            children.append(p)
            writer.close()
            pipes.append(reader)
        for pipe in pipes:
            _receive(pipe, "ready")
        starts[0].set()
        if not crash:
            starts[1].set()
        entered = [_receive(pipes[0], "entered")]
        starts[1].set()
        entered.append(_receive(pipes[1], "entered"))
        if sorted(entered) != [[0, 1], [1, 0]]:
            raise RuntimeError("Expected one owner and one waiting process")
        if crash:
            if entered[0] != [1, 0]:
                raise RuntimeError("Missing owner")
            killed = time.perf_counter()
            children[0].terminate()
            children[0].join(3)
            if children[0].is_alive() or children[0].exitcode == 0:
                raise RuntimeError("Synthetic owner did not terminate")
        release.set()
        done = [_receive(pipe, "done") for pipe in pipes[int(crash) :]]
        finished = time.perf_counter()
        for child in children[int(crash) :]:
            child.join(5)
            if child.exitcode != 0:
                raise RuntimeError("Unclean worker shutdown")
        rows = [row for _, _, batch in done for row in batch]
        calls = sum(d[0] for d in done) + int(crash)
        takeovers = sum(d[1] for d in done)
        if (
            calls != 1 + int(crash)
            or takeovers != int(crash)
            or len({i for i, _ in rows}) != len(rows)
            or len({v for _, v in rows}) != 1
        ):
            raise RuntimeError("Unexpected duplicate work or delivery")
        result = {
            "worker_processes": 2,
            "submitted": 2 * per_worker,
            "completed": len(rows),
            "distinct_receipts": 1,
            "provider_starts": calls,
            "takeovers": takeovers,
            "lease_ms": ttl_ms,
            "terminated_workers": int(crash),
        }
        if crash:
            result["recovery_ms"] = round((finished - killed) * 1000, 3)
        return result
    finally:
        release.set()
        for child in children:
            if child.is_alive():
                child.terminate()
            child.join(3)
        for pipe in pipes:
            pipe.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--json", type=Path)
    args = p.parse_args()
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    data = {"healthy": run_pair(url), "owner_death": run_pair(url, crash=True)}
    print(json.dumps(data, indent=2))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        with args.json.open("x", encoding="utf-8") as output:
            json.dump(data, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()

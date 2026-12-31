"""Run an isolated replay with independent candidate indexes on Redis Search."""

import asyncio
import os
from dataclasses import asdict

from redis.asyncio import Redis

from cache_lab.dataset import SPLITS, Trial, corpus
from cache_lab.scope import Context, make_scope
from cache_lab.store import Candidate
from gateway.contracts import Chat, Message, Principal

from .comparison import compare
from .control import Blocked, rehearsal
from .encoders import Encoders


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


async def scopes(lab):
    versions = {}
    for split in SPLITS:
        user = Principal(tenant="lab", app="migration", subject=split, authz_epoch=1)
        chat = Chat(model="demo", messages=[Message(role="user", content="fixture")])
        scope = make_scope(lab.secret, user, chat, Context("demo", "demo-v1"))
        versions[split] = await lab.begin(scope)
    return versions


async def switch_under_load(run, route, requests, lookups):
    """Pause one in-flight probe per FAQ after it captured the current route.

    Replay precomputed query embeddings keyed by *both* space and text. No new
    model inference occurs in this controlled scheduling experiment.
    """
    entered = asyncio.Queue()
    release = asyncio.Event()
    attempts = []

    async def replay_vector(space, texts):
        attempts.append(space.tag)
        if space == run.spaces[route.active]:
            entered.put_nowait(1)
            await release.wait()
        return tuple(lookups[space][text] for text in texts)

    jobs = [
        asyncio.create_task(run.probe(ver, text, replay_vector, k=1)) for ver, text, _ in requests
    ]
    try:
        async with asyncio.timeout(15):
            for _ in jobs:
                await entered.get()
            after = await run.switch_probe(route)
            release.set()
            results = await asyncio.gather(*jobs)
    finally:
        release.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
    correct = sum(
        plan == after and len(matches) == 1 and matches[0].entry_id == expected
        for (plan, matches), (_, _, expected) in zip(results, requests, strict=True)
    )
    check(correct == len(requests), "Superseded read or missing FAQ")
    check(len(attempts) == 2 * len(requests), "Unexpected replay count")
    return after, {
        "in_flight": len(jobs),
        "correct": correct,
        "restarted": len(attempts) - len(jobs),
    }


async def run_on(db, models=False):
    entries, cases, corpus_id = corpus()
    enc = Encoders(models)
    spaces = [enc.old, enc.new]
    texts = tuple(row["question"] for row in entries.values())
    source = await enc(enc.old, texts)
    query_texts = tuple(c.question for c in cases)
    lookups = {}
    for space in spaces:
        vectors = await enc(space, query_texts)
        lookups[space] = dict(zip(query_texts, vectors, strict=True))

    async with rehearsal(db, *spaces) as run:
        initial = await run.snapshot()
        versions = await scopes(run.lab)
        labels = {}
        requests = []
        for (name, row), vec in zip(entries.items(), source, strict=True):
            version = versions[row["split"]]
            ticket = await run.lab.reviewed_fixture(
                version, row["question"], row["answer"], ttl_ms=600_000
            )
            check(ticket, "Fixture review failed")
            ref = await run.seed(initial, ticket, vec)
            labels[ref.entry_id] = name
            requests.append((version, ticket.question, ref.entry_id))

        try:
            await run.switch_probe(initial)
        except Blocked:
            check(await run.snapshot() == initial, "Pointer moved despite failed verification")
        else:
            raise RuntimeError("An empty destination passed verification")
        # The shadow's stored vectors are freshly computed from authorized source questions.
        first = await run.backfill(initial, enc, batch_size=len(entries))
        repeat = await run.backfill(initial, enc)
        check(
            first.written == repeat.current == len(entries) and repeat.embedded == 0,
            "Incomplete or duplicate backfill",
        )

        paired = [[], []]
        for case in cases:
            for i, space in enumerate(spaces):
                hits = await run.candidates(
                    initial, versions[case.split], lookups[space][case.question], shadow=bool(i)
                )
                check(len(hits) == 3, "Incomplete top-k response")
                candidates = tuple(
                    Candidate(labels[h.entry_id], h.question, h.similarity) for h in hits
                )
                check(
                    all(entries[c.entry_id]["split"] == case.split for c in candidates),
                    "Unexpected cross-partition result",
                )
                paired[i].append(Trial(case, candidates))
        # Synthetic scores have no semantic interpretation.
        metrics = compare(*paired) if models else None

        # Only the internal probe pointer changes. There is no serving switch in this lab.
        shadow, forward = await switch_under_load(run, initial, requests, lookups)
        previous, backward = await switch_under_load(run, shadow, requests, lookups)
        check(
            previous.active == initial.active and previous.epoch == initial.epoch + 2,
            "Rollback must advance the generation",
        )
        return {
            "schema": 1,
            "mode": "models" if models else "fixtures",
            "corpus": corpus_id,
            "spaces": [
                {
                    "version": s.version,
                    "dimensions": s.dim,
                    "tag": s.tag,
                    "embedding_inputs": enc.inputs[s.tag],
                }
                for s in spaces
            ],
            "records": len(entries),
            "paired_queries": len(cases),
            "early_switch_blocked": True,
            "backfill": asdict(first),
            "repeat": asdict(repeat),
            "path": [[r.epoch, r.active] for r in (initial, shadow, previous)],
            "cutover": forward,
            "rollback": backward,
            "comparison": metrics,
            "semantic_serving": False,
        }


async def live(models=False):
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    async with Redis.from_url(
        url, protocol=2, decode_responses=False, socket_connect_timeout=3, socket_timeout=5
    ) as db:
        return await run_on(db, models)

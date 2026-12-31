"""Run against a disposable local Redis with Search. Never call a generation API."""

import argparse
import asyncio
import math
import os

from redis.asyncio import Redis

from gateway.contracts import Chat, Message, Principal

from .examples import EXAMPLES
from .policy import choose
from .scope import Context, make_scope
from .store import Space, sandbox

MODEL = "sentence-transformers/all-MiniLM-L6-v2"
REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"


def vectors(use_model: bool):
    texts = list(dict.fromkeys(s for ex in EXAMPLES for s in (ex.stored, ex.incoming)))
    if use_model:
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError:
            raise SystemExit("Install requirements-ml.txt to use --minilm.") from None
        local = os.getenv("MINILM_PATH")
        model = SentenceTransformer(
            local or MODEL,
            device="cpu",
            trust_remote_code=False,
            revision=None if local else REVISION,
            local_files_only=bool(local),
        )
        values = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
        version = "local-override" if local else REVISION
        print("Sentence Transformers using", local or f"{MODEL}@{REVISION}")
        return Space(f"{MODEL}:{version}:mean:l2:v1", values.shape[1]), dict(
            zip(texts, values, strict=True)
        )

    # Use manually constructed near-collisions, no model or network needed.
    # A synthetic score says nothing about a real encoder's quality.
    print("Synthetic vectors only. Use --minilm for measured cosine scores.")
    seeds = list(dict.fromkeys(ex.stored for ex in EXAMPLES))
    dim = len(seeds) + 1
    values = {}
    for ex in EXAMPLES:
        i = seeds.index(ex.stored)
        v = [0.0] * dim
        v[i] = 1.0
        values[ex.stored] = v
        if ex.incoming != ex.stored:
            incoming = v.copy()
            incoming[i], incoming[-1] = 0.99, math.sqrt(1 - 0.99**2)
            values[ex.incoming] = incoming
    return Space("synthetic-collisions-v1", dim), values


async def run(space, values):
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    user = Principal(tenant="example", app="demo", subject="alice", authz_epoch=1)
    other = user.model_copy(update={"subject": "bob"})
    context = Context("demo", "demo-v1")

    def request(text):
        return Chat(model="demo", messages=[Message(role="user", content=text)])

    async with Redis.from_url(
        url, protocol=2, decode_responses=False, socket_connect_timeout=2, socket_timeout=3
    ) as db:
        async with sandbox(db, space) as index:
            ids = {}
            for ex in EXAMPLES:
                if ex.stored not in ids:
                    scope = make_scope(index.secret, user, request(ex.stored), context)
                    ids[ex.stored] = await index.add_fixture(
                        scope, ex.stored, ex.answer, values[ex.stored]
                    )
            wrong_user = make_scope(index.secret, other, request(EXAMPLES[0].stored), context)
            if await index.nearest(wrong_user, values[EXAMPLES[0].stored]):
                raise RuntimeError("Isolation failure")
            print("Other user returned zero candidates.")
            print(f"{'case':22} {'paired cosine':>13}  {'label':9} policy")
            for ex in EXAMPLES:
                scope = make_scope(index.secret, user, request(ex.incoming), context)
                matches = await index.nearest(scope, values[ex.incoming], k=len(ids))
                paired = next(c for c in matches if c.entry_id == ids[ex.stored])
                decision = choose(ex.incoming, tuple(matches))
                outcome = "abstain"
                if decision is not None:
                    if decision not in {c.entry_id for c in matches}:
                        raise ValueError("choose returned an ID outside the candidate list")
                    answer = await index.read_fixture(scope, decision)
                    if answer is None:
                        outcome = "unavailable"
                    elif ex.reusable and decision == paired.entry_id:
                        outcome = "correct reuse"
                    else:
                        outcome = "WRONG REUSE"
                label = "reuse" if ex.reusable else "reject"
                print(f"{ex.name:22} {paired.similarity:13.6f}  {label:9} {outcome}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minilm", action="store_true", help="Run a real CPU encoder")
    args = parser.parse_args()
    asyncio.run(run(*vectors(args.minilm)))

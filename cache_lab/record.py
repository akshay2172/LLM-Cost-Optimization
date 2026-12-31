"""Capture fresh top-k results in two disposable, split-specific Redis indexes."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from redis.asyncio import Redis

from gateway.contracts import Chat, Message, Principal

from .dataset import ENCODERS, SPLITS, TOP_K, corpus, space_for
from .scope import Context, make_scope
from .store import sandbox


def encode(encoder, texts):
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError:
        raise SystemExit("Install requirements-ml.txt for live recording.") from None
    model_name, revision = ENCODERS[encoder]
    local = os.getenv("MINILM_PATH" if encoder == "l6" else "PARAPHRASE_PATH")
    if local:
        import hashlib

        with (Path(local) / "model.safetensors").open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != WEIGHTS[encoder]:
                raise ValueError("Local weights do not match the requested encoder.")
    model = SentenceTransformer(
        local or model_name,
        local_files_only=bool(local),
        revision=None if local else revision,
        device="cpu",
        trust_remote_code=False,
    )
    vectors = model.encode(texts, batch_size=32, normalize_embeddings=True, show_progress_bar=False)
    if vectors.shape != (len(texts), space_for(encoder).dim):
        raise ValueError("Mismatched encoder dimensions")
    return dict(zip(texts, vectors, strict=True))


async def capture(db, space, entries, cases, vectors):
    user = Principal(tenant="lab", app="faq", subject="tester", authz_epoch=1)
    result = {}
    for split in SPLITS:
        # No vectors or answers move between splits. Only corpus questions seed Redis.
        async with sandbox(db, space) as idx:

            def labels(question, index=idx):
                chat = Chat(model="demo", messages=[Message(role="user", content=question)])
                return make_scope(index.secret, user, chat, Context("demo", "demo-v1"))

            keys = {}
            for name, row in entries.items():
                if row["split"] != split:
                    continue
                text = row["question"]
                rid = await idx.add_fixture(labels(text), text, row["answer"], vectors[text])
                keys[rid] = name
            for case in cases:
                if case.split != split:
                    continue
                scope = labels(case.question)
                matches = await idx.nearest(scope, vectors[case.question], TOP_K)
                if len(matches) != TOP_K:
                    raise RuntimeError("Incomplete search results. Check Redis Search and expiry.")
                ranking = []
                for candidate in matches:
                    key = keys[candidate.entry_id]
                    if await idx.read_fixture(scope, candidate.entry_id) != entries[key]["answer"]:
                        raise RuntimeError("Answer missing, expired or inconsistent")
                    ranking.append([key, candidate.similarity])
                result[case.key] = ranking
    return result


def write_snapshot(output, payload):
    output.parent.mkdir(exist_ok=True, parents=True)
    with output.open("x", encoding="utf-8") as f:
        json.dump(payload, f, indent=1)


async def run(encoder, destination):
    output = destination / f"rankings-{encoder}.json"
    if output.exists():
        raise SystemExit(f"{output} already exists. Choose a new directory with --out.")
    entries, cases, fingerprint = corpus()
    vectors = encode(encoder, [case.question for case in cases])
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    space = space_for(encoder)
    async with Redis.from_url(
        url, protocol=2, decode_responses=False, socket_connect_timeout=3, socket_timeout=5
    ) as db:
        ranking = await capture(db, space, entries, cases, vectors)
    payload = {"space": space.version, "corpus": fingerprint, "ranking": ranking}
    write_snapshot(output, payload)
    print(f"Saved {len(ranking)} query rankings to {output}")


WEIGHTS = {
    "l6": "53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db",
    "l3": "cf1e4e2d420c664973037c3c73125d7a8fc69952495093ef8f50596f8943a433",
}

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--encoder", choices=list(ENCODERS), default="l6")
    ap.add_argument("--out", type=Path, default=Path("runs"))
    args = ap.parse_args()
    asyncio.run(run(args.encoder, args.out))

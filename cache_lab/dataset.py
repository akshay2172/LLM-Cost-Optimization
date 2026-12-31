"""A fixed, artificial FAQ corpus. The labels are never input to the encoder or policy."""

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

from .store import Candidate, Space

BENCH = Path(__file__).resolve().parents[1] / "benchmarks"
SPLITS = ("dev", "holdout")
ENCODERS = {
    "l6": ("sentence-transformers/all-MiniLM-L6-v2", "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"),
    "l3": (
        "sentence-transformers/paraphrase-MiniLM-L3-v2",
        "4ca70771034acceecb2e72475f72050fcdde4ddc",
    ),
}
TOP_K = 3


def space_for(encoder: str) -> Space:
    model, rev = ENCODERS[encoder]
    return Space(f"{model}@{rev}:mean:l2:raw-text:v1", 384)


@dataclass(frozen=True)
class Case:
    key: str
    split: str
    kind: str
    question: str
    expected: str | None  # ID of the one reusable answer, or abstain


@dataclass(frozen=True)
class Trial:
    case: Case
    candidates: tuple[Candidate, ...]


def corpus(path=BENCH / "families.json"):
    families = json.loads(path.read_text(encoding="utf-8"))
    by_id = {}
    questions = set()
    cases = []
    for row in families:
        split, key = row["split"], row["id"]
        if split not in SPLITS or not key or key in by_id or not row["answer"].strip():
            raise ValueError("Each family needs a unique ID, split and reviewed answer.")
        by_id[key] = row
        inputs = [("exact", row["question"], key)]
        inputs += [("paraphrase", q, key) for q in row["paraphrases"]]
        inputs += [(q["kind"], q["text"], None) for q in row["incompatible"]]
        for i, (kind, question, expected) in enumerate(inputs):
            if not question.strip() or question.casefold() in questions:
                raise ValueError(f"Empty or repeated input in {key}")
            if expected is None and kind in {"paraphrase", "exact"}:
                raise ValueError("Incompatible question labeled positive")
            questions.add(question.casefold())
            cases.append(Case(f"{key}.{i}", split, kind, question, expected))
    # Ignore line endings and JSON layout when verifying a replay.
    canonical = json.dumps(families, sort_keys=True, ensure_ascii=False).encode()
    return by_id, cases, hashlib.sha256(canonical).hexdigest()


def replay(encoder, path=None):
    entries, cases, fingerprint = corpus()
    path = path or BENCH / f"rankings-{encoder}.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    if saved["space"] != space_for(encoder).version or saved["corpus"] != fingerprint:
        raise ValueError("Corpus or encoder changed. Record a new run before scoring.")
    if set(saved["ranking"]) != {q.key for q in cases}:
        raise ValueError("Missing or unexpected query IDs")
    trials = []
    for case in cases:
        hits = saved["ranking"][case.key]
        if len(hits) != TOP_K or len({key for key, _ in hits}) != TOP_K:
            raise ValueError("Expected distinct top-k candidates")
        candidates = []
        last = 1.0
        for name, score in hits:
            if name not in entries or entries[name]["split"] != case.split:
                raise ValueError("Candidate from wrong partition")
            if not math.isfinite(score) or not -1 <= score <= last:
                raise ValueError("Scores must be finite and in descending order")
            candidates.append(Candidate(name, entries[name]["question"], score))
            last = score
        trials.append(Trial(case, tuple(candidates)))
    return trials

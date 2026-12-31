"""High precision equivalence classes. Similarity alone cannot authorize a hit."""

import math
import re
from collections.abc import Sequence

from .store import Candidate

# Only complete, unmodified definition requests belong to these classes.
TOPICS = (
    "semantic caching",
    "semantic cache",
    "redis",
    "redis key ttl",
    "cosine similarity",
    "binary search",
    "a binary search tree",
    "a vector embedding",
    "a cache hit",
    "a cache miss",
    "retrieval augmented generation",
    "a database index",
    "a redis key",
)
DEFINITION = re.compile(
    r"(?:what is|define|explain|give a definition of) ("
    + "|".join(map(re.escape, TOPICS))
    + r")[?.]?",
    re.ASCII | re.I,
)
TTL = re.compile(
    r"(?:what does a ttl do for a redis key|what is the purpose of a redis key ttl|what is a redis key ttl)[?.]?",
    re.ASCII | re.I,
)


def intent(question: str) -> str | None:
    text = question.strip()
    if TTL.fullmatch(text):
        return "redis key ttl"
    if m := DEFINITION.fullmatch(text):
        topic = m[1].lower()
        return "semantic caching" if topic == "semantic cache" else topic
    # Preserve the entire predicate byte for byte (entities, quantities, units,
    # negatives and modifiers). Do not generalize to bare "what/which" broadly.
    if m := re.fullmatch(r"(?:What|Which) ((?:setting|condition|filter|chart) [^?\n]+)\?", text):
        return "selector:" + m[1]
    if m := re.fullmatch(r"How (?:do|can) I ((?:filter|display|list|sort) [^?\n]+)\?", text):
        return "procedure:" + m[1]
    return None


def choose(question: str, candidates: Sequence[Candidate]) -> str | None:
    if not question.strip():
        return None
    exact = [c for c in candidates if c.question == question]
    if exact:
        return exact[0].entry_id if len(exact) == 1 else None
    key = intent(question)
    if key is None:
        return None
    matches = [
        c
        for c in candidates
        if math.isfinite(c.similarity) and 0.92 <= c.similarity <= 1 and intent(c.question) == key
    ]
    return matches[0].entry_id if len(matches) == 1 else None


def valid_response(*, question: str, answer: str, finish: str) -> bool:
    return (
        finish == "stop"
        and bool(question.strip())
        and bool(answer.strip())
        and len(answer) <= 16000
        and "\x00" not in answer
    )


def admit(*, question: str, answer: str, finish: str, reviewed: bool) -> bool:
    return reviewed is True and valid_response(question=question, answer=answer, finish=finish)

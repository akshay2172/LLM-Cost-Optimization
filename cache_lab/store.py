"""Disposable Redis infrastructure. Only reviewed synthetic fixtures belong here."""

import hashlib
import math
import re
import secrets
import struct
import time
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

from redis.asyncio import Redis

from .scope import Scope


@dataclass(frozen=True)
class Space:
    version: str  # encoder revision + pooling + normalization + preprocessing
    dim: int

    @property
    def tag(self):
        name = f"{self.version}|{self.dim}|float32|cosine"
        return hashlib.sha256(name.encode()).hexdigest()[:24]

    def pack(self, vector: Sequence[float]) -> bytes:
        if len(vector) != self.dim or not math.isclose(math.hypot(*vector), 1, abs_tol=1e-4):
            raise ValueError("Expected a finite unit vector in this embedding space")
        return struct.pack(f"<{self.dim}f", *vector)


@dataclass(frozen=True)
class Candidate:
    entry_id: str
    question: str
    similarity: float


def now_ms():
    return time.time_ns() // 1_000_000


def _checked(scope: Scope):
    # TAG filters accept only server-generated hexadecimal values.
    if not all(re.fullmatch("[0-9a-f]{64}", s) for s in (scope.owner, scope.context)):
        raise ValueError("Invalid scope")
    return scope


def _usable(fields: dict[bytes, bytes], scope: Scope):
    expiry = fields.get(b"expires_ms", b"")
    return (
        fields.get(b"owner") == scope.owner.encode()
        and fields.get(b"context") == scope.context.encode()
        and fields.get(b"source") == b"reviewed-fixture"
        and expiry.isdigit()
        and len(expiry) <= 16
        and int(expiry) > now_ms()
    )


class FixtureIndex:
    def __init__(self, db: Redis, space: Space):
        self.db = db
        self.space = space
        self.secret = secrets.token_bytes(32)
        self.name = f"gwlab:{space.tag}:{uuid4().hex}"
        self.prefix = self.name + ":item:"

    def _key(self, scope: Scope, entry_id: str):
        _checked(scope)
        if not re.fullmatch("[0-9a-f]{32}", entry_id):
            raise ValueError("Invalid entry ID")
        return f"{self.prefix}{scope.owner}:{scope.context}:{entry_id}"

    async def add_fixture(
        self,
        scope: Scope,
        question: str,
        answer: str,
        vector: Sequence[float],
        ttl_ms: int = 600_000,
    ) -> str:
        """Test setup only. There is deliberately no corresponding HTTP endpoint."""
        if not question.strip() or not answer.strip() or not 0 < ttl_ms <= 600_000:
            raise ValueError("Empty fixture or invalid TTL")
        entry_id = uuid4().hex
        key = self._key(scope, entry_id)
        expires = now_ms() + ttl_ms
        fields = {
            "owner": scope.owner,
            "context": scope.context,
            "source": "reviewed-fixture",
            "question": question,
            "answer": answer,
            "expires_ms": expires,
            "vector": self.space.pack(vector),
        }
        async with self.db.pipeline(transaction=True) as batch:
            batch.hset(key, mapping=fields)
            batch.pexpireat(key, expires)
            await batch.execute()
        return entry_id

    async def nearest(self, scope: Scope, vector: Sequence[float], k: int = 3) -> list[Candidate]:
        _checked(scope)
        if type(k) is not int or not 1 <= k <= 10:
            raise ValueError("k out of range")
        query = (
            f"(@owner:{{{scope.owner}}} @context:{{{scope.context}}})"
            f"=>[KNN {k} @vector $blob AS distance]"
        )
        result = await self.db.execute_command(
            "FT.SEARCH",
            self.name,
            query,
            "PARAMS",
            2,
            "blob",
            self.space.pack(vector),
            "SORTBY",
            "distance",
            "ASC",
            "RETURN",
            6,
            "owner",
            "context",
            "source",
            "expires_ms",
            "question",
            "distance",
            "LIMIT",
            0,
            k,
            "DIALECT",
            2,
        )
        candidates = []
        for key, fields in zip(result[1::2], result[2::2], strict=True):
            if not fields:  # A candidate may have expired during the search.
                continue
            row = dict(zip(fields[::2], fields[1::2], strict=True))
            if not _usable(row, scope):
                continue
            entry_id = key.rsplit(b":", 1)[-1].decode()
            if key != self._key(scope, entry_id).encode():
                continue
            score = 1 - float(row[b"distance"])
            if math.isfinite(score):
                candidates.append(
                    Candidate(entry_id, row[b"question"].decode(), min(1.0, max(-1.0, score)))
                )
        return candidates

    async def read_fixture(self, scope: Scope, entry_id: str) -> str | None:
        # Revalidate the exact partition and expiry after the decision.
        row = await self.db.hgetall(self._key(scope, entry_id))
        if not _usable(row, scope) or not row.get(b"answer"):
            return None
        return row[b"answer"].decode()


@asynccontextmanager
async def sandbox(db: Redis, space: Space):
    """Each run owns its unique index. Cleanup cannot drop an existing user index."""
    index = FixtureIndex(db, space)
    await db.execute_command(
        "FT.CREATE",
        index.name,
        "ON",
        "HASH",
        "PREFIX",
        1,
        index.prefix,
        "SCHEMA",
        "owner",
        "TAG",
        "context",
        "TAG",
        "vector",
        "VECTOR",
        "FLAT",
        6,
        "TYPE",
        "FLOAT32",
        "DIM",
        space.dim,
        "DISTANCE_METRIC",
        "COSINE",
    )
    try:
        yield index
    finally:
        await db.execute_command("FT.DROPINDEX", index.name, "DD")

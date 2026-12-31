"""Redis lab for expiry, scoped revocation and two-index migration.

Only trusted synthetic fixtures get tickets here. This module has no HTTP path, serving
decision, automatic admission, or automatic migration policy.
"""

import argparse
import asyncio
import hashlib
import json
import os
import secrets
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import WatchError

from gateway.contracts import Chat, Message, Principal

from .dataset import space_for
from .scope import Context, Scope, make_scope
from .store import Space, _checked, _usable, now_ms, sandbox


@dataclass(frozen=True)
class Version:
    base: Scope
    revision: str

    @property
    def partition(self):
        tag = hashlib.sha256(f"{self.base.context}:{self.revision}".encode()).hexdigest()
        return Scope(self.base.owner, tag)


@dataclass(frozen=True)
class Ticket:
    version: Version
    entry_id: str
    question: str
    answer: str
    expires_ms: int

    def fingerprint(self):
        # The approval registry is trusted. A digest detects a row inconsistent with it.
        return hashlib.sha256(
            json.dumps(
                [self.entry_id, self.version.revision, self.question, self.answer, self.expires_ms]
            ).encode()
        ).digest()


@dataclass(frozen=True)
class Embedding:
    space: Space
    values: tuple[float, ...]


class Lab:
    def __init__(self, db, indexes):
        self.db = db
        self.indexes = indexes
        self.root = f"gwlab:reviews:{uuid4().hex}:"
        self.keys = set()
        self.secret = secrets.token_bytes(32)

    def _registry(self, scope):
        _checked(scope)
        key = f"{self.root}{scope.owner}:{scope.context}"
        self.keys.add(key)
        return key

    async def begin(self, scope):
        """Take this snapshot before starting review, generation or re-embedding."""
        key = self._registry(scope)
        async with self.db.pipeline(transaction=True) as p:
            p.hsetnx(key, "revision", uuid4().hex)
            p.expire(key, 900)
            p.hget(key, "revision")
            _, _, rev = await p.execute()
        return Version(scope, rev.decode())

    async def reviewed_fixture(self, version, question, answer, *, ttl_ms, source_expires_ms=None):
        """Test setup. The caller provides the result of review, never an HTTP client."""
        if type(ttl_ms) is not int or (
            source_expires_ms is not None and type(source_expires_ms) is not int
        ):
            raise TypeError("Deadlines and lifetimes use integer milliseconds")
        now = now_ms()
        if ttl_ms <= 0 or not question.strip() or not answer.strip():
            return None
        deadline = now + min(ttl_ms, 600_000)
        if source_expires_ms is not None:
            deadline = min(deadline, source_expires_ms)
        if deadline <= now:
            return None
        ticket = Ticket(version, uuid4().hex, question, answer, deadline)
        key = self._registry(version.base)
        async with self.db.pipeline(transaction=True) as p:
            await p.watch(key)
            if await p.hget(key, "revision") != version.revision.encode():
                return None
            p.multi()
            p.hset(key, ticket.entry_id, ticket.fingerprint())
            try:
                await p.execute()
            except WatchError:
                return None
        return ticket

    def _index(self, slot, vector):
        index = self.indexes[slot]
        if index.space != vector.space:
            raise ValueError("Wrong vector space, even if dimensions match")
        return index

    async def publish(self, slot, ticket, vector):
        """Publish a reviewed fixture under its ORIGINAL absolute deadline."""
        index = self._index(slot, vector)
        scope = ticket.version.partition
        key = index._key(scope, ticket.entry_id)
        registry = self._registry(ticket.version.base)
        fields = {
            "owner": scope.owner,
            "context": scope.context,
            "source": "reviewed-fixture",
            "question": ticket.question,
            "answer": ticket.answer,
            "expires_ms": ticket.expires_ms,
            "vector": index.space.pack(vector.values),
        }
        async with self.db.pipeline(transaction=True) as p:
            await p.watch(registry)
            rev, approved = await p.hmget(registry, ["revision", ticket.entry_id])
            if (
                rev != ticket.version.revision.encode()
                or approved != ticket.fingerprint()
                or now_ms() >= ticket.expires_ms
            ):
                return False
            p.multi()
            p.hset(key, mapping=fields)
            p.pexpireat(key, ticket.expires_ms)
            try:
                await p.execute()
            except WatchError:
                return False  # A concurrent change wins. Do not retry stale work.
        return True

    async def inspect(self, slot, version, entry_id):
        """Look up the approval and row together after vector retrieval."""
        partition = version.partition
        item = self.indexes[slot]._key(partition, entry_id)
        async with self.db.pipeline(transaction=True) as p:
            p.hmget(self._registry(version.base), ["revision", entry_id])
            p.hgetall(item)
            (rev, approved), row = await p.execute()
        if rev != version.revision.encode() or not approved or not _usable(row, partition):
            return None
        try:
            observed = Ticket(
                version,
                entry_id,
                row[b"question"].decode(),
                row[b"answer"].decode(),
                int(row[b"expires_ms"]),
            )
        except (KeyError, ValueError):
            return None
        return observed if observed.fingerprint() == approved else None

    async def candidates(self, slot, version, vector, k=3):
        index = self._index(slot, vector)
        results = await index.nearest(version.partition, vector.values, k)
        valid = []
        for result in results:
            ticket = await self.inspect(slot, version, result.entry_id)
            if ticket is not None and ticket.question == result.question:
                valid.append(result)
        return valid

    async def quarantine(self, version, entry_id):
        """Remove this review and its copies in every active space."""
        keys = [idx._key(version.partition, entry_id) for idx in self.indexes.values()]
        registry = self._registry(version.base)
        async with self.db.pipeline(transaction=True) as p:
            await p.watch(registry)
            if await p.hget(registry, "revision") != version.revision.encode():
                return False
            p.multi()
            p.hdel(registry, entry_id)
            p.delete(*keys)
            try:
                removed, _ = await p.execute()
            except WatchError:
                return False
        return bool(removed)

    async def invalidate(self, scope):
        """Revoke one owner/context across all spaces. Old rows expire on their own."""
        return await self.db.delete(self._registry(scope))


@asynccontextmanager
async def experiment(db, spaces):
    if not spaces or len(set(spaces.values())) != len(spaces):
        raise ValueError("Supply a distinct version for each encoder")
    async with AsyncExitStack() as stack:
        indexes = {
            name: await stack.enter_async_context(sandbox(db, space))
            for name, space in spaces.items()
        }
        lab = Lab(db, indexes)
        try:
            yield lab
        finally:
            if lab.keys:
                await db.delete(*lab.keys)


async def demonstrate(real=False):
    question = "How do I filter audit events older than 30 days?"
    answer = "Keep events older than 30 days, excluding the boundary."
    if real:
        from .record import encode

        vectors = {
            key: Embedding(space_for(key), tuple(encode(key, [question])[question]))
            for key in ("l6", "l3")
        }
    else:
        vectors = {
            "l6": Embedding(Space("synthetic-original", 2), (1.0, 0.0)),
            "l3": Embedding(Space("synthetic-shadow", 2), (0.0, 1.0)),
        }
    print("Real encoders" if real else "Synthetic vectors")
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    user = Principal(tenant="lab", app="faq", subject="alice", authz_epoch=1)
    chat = Chat(model="demo", messages=[Message(role="user", content=question)])
    async with Redis.from_url(url, protocol=2, decode_responses=False, socket_timeout=5) as db:
        async with experiment(db, {k: v.space for k, v in vectors.items()}) as lab:
            base = make_scope(lab.secret, user, chat, Context("demo", "demo-v1"))
            v = await lab.begin(base)
            ticket = await lab.reviewed_fixture(v, question, answer, ttl_ms=60_000)
            for slot, vector in vectors.items():
                if not await lab.publish(slot, ticket, vector):
                    raise RuntimeError("Publication failed")
                matches = await lab.candidates(slot, v, vector)
                if len(matches) != 1 or await lab.inspect(slot, v, ticket.entry_id) != ticket:
                    raise RuntimeError("Re-embedding changed the approved answer or expiry")
            print("Independent indexes contain the same reviewed answer and deadline.")
            if not await lab.quarantine(v, ticket.entry_id):
                raise RuntimeError("Could not revoke the answer")
            for slot, vector in vectors.items():
                if await lab.publish(slot, ticket, vector) or await lab.candidates(slot, v, vector):
                    raise RuntimeError("Revoked answer resurfaced")
            print("Quarantine blocked rollback and delayed re-embedding in both spaces.")
            approved = await lab.reviewed_fixture(v, question, answer, ttl_ms=60_000)
            await lab.invalidate(base)
            fresh = await lab.begin(base)
            if fresh == v or await lab.publish("l3", approved, vectors["l3"]):
                raise RuntimeError("Old generation is still valid")
            print("Scope invalidation blocked the stale writer.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", action="store_true", help="Use two real CPU encoders")
    args = parser.parse_args()
    asyncio.run(demonstrate(args.models))

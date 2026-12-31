"""Two disposable indexes share a reviewed source and a versioned read pointer.

The bounded manifest is for a teaching lab on one Redis primary. It contains no text.
Only the trusted fixture loader can add approvals. No provider response enters the lab.
"""

import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

from redis.exceptions import WatchError

from cache_lab.lifecycle import Embedding, Ticket, Version, experiment
from cache_lab.scope import Scope
from cache_lab.store import Space, _checked, _usable, now_ms

CAPACITY = 64
SLOTS = ("old", "new")


class Blocked(RuntimeError):
    """Incomplete evidence or lost state. Never infer a default active space."""


class Stale(Blocked):
    """Another operation changed the generation. Obtain a fresh snapshot."""


@dataclass(frozen=True)
class Route:
    run: str
    epoch: int
    active: str

    @property
    def standby(self):
        return "old" if self.active == "new" else "new"


@dataclass(frozen=True)
class Ref:
    version: Version
    entry_id: str
    expires_ms: int
    old: str = ""
    new: str = ""

    def pack(self):
        base = self.version.base
        return json.dumps(
            [base.owner, base.context, self.version.revision, self.expires_ms, self.old, self.new],
            separators=(",", ":"),
        )

    @classmethod
    def unpack(cls, ident, raw):
        owner, context, rev, deadline, old, new = json.loads(raw)
        base = _checked(Scope(owner, context))
        if not all(re.fullmatch("[0-9a-f]{32}", x) for x in (rev, ident)):
            raise ValueError("Invalid registry references")
        if type(deadline) is not int or deadline <= 0 or not (old or new):
            raise ValueError("Invalid manifest row")
        if not all(
            isinstance(x, str) and (not x or re.fullmatch("[0-9a-f]{64}", x)) for x in (old, new)
        ):
            raise ValueError("Invalid vector digest")
        return cls(Version(base, rev), ident, deadline, old, new)

    def recorded(self, slot, blob):
        return replace(self, **{slot: hashlib.sha256(blob).hexdigest()})


@dataclass
class Progress:
    scanned: int = 0
    embedded: int = 0
    written: int = 0
    current: int = 0
    withdrawn: int = 0
    unavailable: int = 0
    conflicts: int = 0


class Migration:
    def __init__(self, lab):
        self.lab, self.db = lab, lab.db
        self.key = lab.root + "rollout"
        self.spaces = {slot: lab.indexes[slot].space for slot in SLOTS}

    def _route(self, state):
        try:
            if any(state[slot.encode()] != self.spaces[slot].tag.encode() for slot in SLOTS):
                raise Blocked("Space binding changed")
            slot, epoch = state[b"active"].decode(), int(state[b"epoch"])
            if slot not in SLOTS or epoch < 1:
                raise ValueError
        except (KeyError, ValueError, TypeError) as exc:
            raise Blocked("Missing or invalid rollout state") from exc
        return Route(self.key, epoch, slot)

    async def snapshot(self):
        keys = [b"old", b"new", b"active", b"epoch"]
        state = await self.db.hmget(self.key, keys)
        if None in state:
            raise Blocked("Missing rollout state")
        return self._route(dict(zip(keys, state, strict=True)))

    async def _manifest(self, client, expected):
        state = await client.hgetall(self.key)
        if self._route(state) != expected:
            raise Stale("This read pointer is obsolete")
        try:
            entries = {
                k[4:].decode(): Ref.unpack(k[4:].decode(), v)
                for k, v in state.items()
                if k.startswith(b"ref:")
            }
            if len(entries) != int(state[b"count"]) or len(entries) > CAPACITY:
                raise ValueError
            return entries
        except (KeyError, ValueError, TypeError) as exc:
            raise Blocked("Incomplete manifest") from exc

    def _key(self, slot, ref):
        return self.lab.indexes[slot]._key(ref.version.partition, ref.entry_id)

    def _registry(self, ref):
        return self.lab._registry(ref.version.base)

    async def _approval(self, client, ref):
        rev, fingerprint = await client.hmget(self._registry(ref), ["revision", ref.entry_id])
        if ref.expires_ms <= now_ms() or rev != ref.version.revision.encode():
            return None
        return fingerprint

    async def _read(self, client, slot, ref, fingerprint):
        """Validate the retained source, including the actual Redis expiry and vector."""
        if not fingerprint:
            return None
        key = self._key(slot, ref)
        row = await client.hgetall(key)
        if not _usable(row, ref.version.partition):
            return None
        space = self.spaces[slot]
        try:
            if (
                row[b"space"] != space.tag.encode()
                or len(row[b"vector"]) != 4 * space.dim
                or hashlib.sha256(row[b"vector"]).hexdigest() != getattr(ref, slot)
                or int(row[b"expires_ms"]) != ref.expires_ms
                or await client.pexpiretime(key) != ref.expires_ms
            ):
                return None
            t = Ticket(
                ref.version,
                ref.entry_id,
                row[b"question"].decode(),
                row[b"answer"].decode(),
                ref.expires_ms,
            )
        except (ValueError, KeyError):
            return None
        return t if t.fingerprint() == fingerprint and now_ms() < t.expires_ms else None

    def _write(self, p, slot, ref, ticket, vector, *, adding=False):
        index = self.lab._index(slot, vector)
        blob = index.space.pack(vector.values)
        ref = ref.recorded(slot, blob)
        scope = ref.version.partition
        key = self._key(slot, ref)
        p.multi()
        p.hset(
            key,
            mapping={
                "owner": scope.owner,
                "context": scope.context,
                "source": "reviewed-fixture",
                "question": ticket.question,
                "answer": ticket.answer,
                "expires_ms": ref.expires_ms,
                "space": index.space.tag,
                "vector": blob,
            },
        )
        p.pexpireat(key, ref.expires_ms)
        p.hset(self.key, "ref:" + ref.entry_id, ref.pack())
        if adding:
            p.hincrby(self.key, "count", 1)
        return ref

    async def seed(self, route: Route, ticket: Ticket, vector: Embedding):
        """Add a previously approved *fixture* to the current primary and manifest."""
        slot = route.active
        ref = Ref(ticket.version, ticket.entry_id, ticket.expires_ms)
        async with self.db.pipeline(transaction=True) as p:
            await p.watch(self.key, self._registry(ref), self._key(slot, ref))
            entries = await self._manifest(p, route)
            if len(entries) >= CAPACITY or ref.entry_id in entries:
                raise Blocked("Manifest full or duplicate entry")
            if ticket.fingerprint() != await self._approval(p, ref):
                raise Blocked("Approval missing, changed or expired")
            if await p.exists(self._key(slot, ref)):
                raise Blocked("Untracked key in this space")
            ref = self._write(p, slot, ref, ticket, vector, adding=True)
            try:
                await p.execute()
            except WatchError as exc:
                raise Stale("Concurrent edit during initial load") from exc
        return ref

    async def _copy(self, route, ticket, vector):
        """A late worker cannot republish after source loss, revocation or cutover."""
        async with self.db.pipeline(transaction=True) as p:
            await p.watch(self.key)
            ref = (await self._manifest(p, route)).get(ticket.entry_id)
            if not ref or ref.version != ticket.version:
                return "unavailable"
            old, new = route.active, route.standby
            await p.watch(self._registry(ref), self._key(old, ref), self._key(new, ref))
            fingerprint = await self._approval(p, ref)
            if not fingerprint:
                return "withdrawn"
            if await self._read(p, old, ref, fingerprint) != ticket:
                return "unavailable"
            if await p.exists(self._key(new, ref)):
                if await self._read(p, new, ref, fingerprint) == ticket:
                    return "current"
                return "unavailable"
            if getattr(ref, new):
                # A previously copied key disappeared. Rebuilding it requires a fresh review.
                return "unavailable"
            self._write(p, new, ref, ticket, vector)
            try:
                await p.execute()
            except WatchError:
                return "conflicts"
        return "written"

    async def backfill(self, route, encode, *, batch_size=8):
        """Re-run after interruption. An intact destination is the durable progress marker."""
        if type(batch_size) is not int or not 1 <= batch_size <= CAPACITY:
            raise ValueError("Invalid batch size")
        entries = list((await self._manifest(self.db, route)).values())
        tally = Progress(scanned=len(entries))
        for start in range(0, len(entries), batch_size):
            if await self.snapshot() != route:
                raise Stale("Backfill generation changed")
            batch = []
            for ref in entries[start : start + batch_size]:
                approved = await self._approval(self.db, ref)
                if not approved:
                    tally.withdrawn += 1
                    continue
                ticket = await self._read(self.db, route.active, ref, approved)
                if ticket is None:
                    tally.unavailable += 1
                elif await self.db.exists(self._key(route.standby, ref)):
                    if ticket == await self._read(self.db, route.standby, ref, approved):
                        tally.current += 1
                    else:
                        tally.unavailable += 1
                elif getattr(ref, route.standby):
                    tally.unavailable += 1
                else:
                    batch.append(ticket)
            if not batch:
                continue
            # Embedding runs outside WATCH. The encoder receives only approved questions.
            target = self.spaces[route.standby]
            vectors = tuple(await encode(target, tuple(t.question for t in batch)))
            if len(vectors) != len(batch):
                raise ValueError("Encoder lost or duplicated a row")
            for v in vectors:
                self.lab._index(route.standby, v).space.pack(v.values)
            tally.embedded += len(batch)
            for ticket, vector in zip(batch, vectors, strict=True):
                outcome = await self._copy(route, ticket, vector)
                setattr(tally, outcome, getattr(tally, outcome) + 1)
        return tally

    async def _searchable(self, client, slot, ref):
        """Verify this exact row is indexed in the expected namespace."""
        key = self._key(slot, ref)
        index = self.lab.indexes[slot]
        scope = ref.version.partition
        query = (
            f"(@owner:{{{scope.owner}}} @context:{{{scope.context}}})"
            "=>[KNN 1 @vector $blob AS distance]"
        )
        blob = await client.hget(key, "vector")
        if not blob:
            return False
        result = await client.execute_command(
            "FT.SEARCH",
            index.name,
            query,
            "NOCONTENT",
            "PARAMS",
            2,
            "blob",
            blob,
            "INKEYS",
            1,
            key,
            "LIMIT",
            0,
            1,
            "DIALECT",
            2,
        )
        return result == [1, key.encode()]

    async def switch_probe(self, route):
        """Cut over or roll back *candidate retrieval only*. No semantic policy is enabled."""
        eligible = 0
        async with self.db.pipeline(transaction=True) as p:
            await p.watch(self.key)
            entries = await self._manifest(p, route)
            watched = {
                key
                for ref in entries.values()
                for key in (self._registry(ref), self._key("old", ref), self._key("new", ref))
            }
            if watched:
                await p.watch(*sorted(watched))
            for ref in entries.values():
                approval = await self._approval(p, ref)
                if not approval:
                    continue
                source = await self._read(p, route.active, ref, approval)
                target = await self._read(p, route.standby, ref, approval)
                if source is None or source != target:
                    raise Blocked("Missing or inconsistent approved copy")
                if not await self._searchable(p, route.standby, ref):
                    raise Blocked("Target index still incomplete")
                eligible += 1
            if not eligible:
                raise Blocked("No approved rows to verify")
            next_route = Route(self.key, route.epoch + 1, route.standby)
            p.multi()
            p.hset(self.key, mapping={"active": next_route.active, "epoch": next_route.epoch})
            try:
                await p.execute()
            except WatchError as exc:
                raise Stale("Data or route changed during verification") from exc
        return next_route

    async def candidates(self, route, version, vector, *, shadow=False, k=3):
        """A shadow result is for measurement. These are candidates, never cached answers."""
        slot = route.standby if shadow else route.active
        if await self.snapshot() != route:
            raise Stale("Read started with an old generation")
        candidates = await self.lab.candidates(slot, version, vector, k)
        async with self.db.pipeline(transaction=True) as p:
            await p.watch(self.key)
            refs = await self._manifest(p, route)
            good = []
            for item in candidates:
                ref = refs.get(item.entry_id)
                if ref is None or ref.version != version:
                    continue
                await p.watch(self._registry(ref), self._key(slot, ref))
                if shadow:
                    await p.watch(self._key(route.active, ref))
                approval = await self._approval(p, ref)
                ticket = await self._read(p, slot, ref, approval)
                if not ticket or ticket.question != item.question:
                    continue
                # A broken shadow cannot disable the primary. A shadow must still
                # correspond to a current approved entry in the primary.
                if shadow and await self._read(p, route.active, ref, approval) != ticket:
                    continue
                good.append(item)
            # Make the last check conditional on all keys read above.
            p.multi()
            p.ping()
            try:
                await p.execute()
            except WatchError as exc:
                raise Stale("Read overlapped a coordinated change") from exc
        return good

    async def probe(self, version, question, encode, *, k=3):
        """Retry one stale probe with a fresh embedding. Never reuse an old-space vector."""
        for _ in range(2):
            route = await self.snapshot()
            (vector,) = await encode(self.spaces[route.active], (question,))
            try:
                return route, await self.candidates(route, version, vector, k=k)
            except Stale:
                continue
        raise Stale("Two superseded reads. Abstain.")


@asynccontextmanager
async def rehearsal(db, old: Space, new: Space):
    for space in (old, new):
        if not space.version.strip() or type(space.dim) is not int or not 1 <= space.dim <= 4096:
            raise ValueError("Supply a versioned, bounded embedding space")
    if old.tag == new.tag:
        raise ValueError("Identical space identifiers")
    async with experiment(db, {"old": old, "new": new}) as lab:
        run = Migration(lab)
        lab.keys.add(run.key)
        async with db.pipeline(transaction=True) as p:
            p.hset(
                run.key,
                mapping={"active": "old", "epoch": 1, "old": old.tag, "new": new.tag, "count": 0},
            )
            p.expire(run.key, 900)
            await p.execute()
        yield run

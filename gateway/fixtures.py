"""Manage only server-owned synthetic fixtures in a disposable Redis index."""

import os
from contextlib import AsyncExitStack

from redis.asyncio import Redis

from cache_lab.examples import FAQ, FAQ_ANSWER, TTL, TTL_ANSWER
from cache_lab.lifecycle import Embedding, experiment
from cache_lab.scope import Context, make_scope
from cache_lab.store import Space

from .contracts import Chat, Message
from .providers import Failure

SPACE = Space("console-synthetic-v1", 2)


class Sandbox:
    def __init__(self, lab, user):
        self.lab = lab
        chat = Chat(model="demo", messages=[Message(role="user", content=FAQ)])
        self.scope = make_scope(lab.secret, user, chat, Context("demo", "demo-v1"))
        self.ids = set()

    @classmethod
    async def open(cls, resources, user):
        async with AsyncExitStack() as stack:
            db = await stack.enter_async_context(
                Redis.from_url(
                    os.environ["REDIS_URL"], protocol=2, socket_timeout=3, socket_connect_timeout=3
                )
            )
            lab = await stack.enter_async_context(experiment(db, {"demo": SPACE}))
            resources.push_async_callback(stack.pop_all().aclose)
            return cls(lab, user)

    async def run(self, action, entry, seconds):
        if action in ("seed", "invalidate"):
            await self.lab.invalidate(self.scope)
            self.ids.clear()
        version = await self.lab.begin(self.scope)
        if action == "seed":
            for question, answer, vector in [
                (TTL, TTL_ANSWER, (1.0, 0.0)),
                (FAQ, FAQ_ANSWER, (0.0, 1.0)),
            ]:
                ticket = await self.lab.reviewed_fixture(
                    version, question, answer, ttl_ms=seconds * 1000
                )
                if not ticket or not await self.lab.publish(
                    "demo", ticket, Embedding(SPACE, vector)
                ):
                    raise Failure(409, "review_expired")
                self.ids.add(ticket.entry_id)
        if action == "quarantine":
            if entry not in self.ids:
                raise Failure(404, "unknown_fixture")
            await self.lab.quarantine(version, entry)
            self.ids.remove(entry)
        rows = []
        for identifier in sorted(self.ids):
            ticket = await self.lab.inspect("demo", version, identifier)
            if ticket:
                rows.append(
                    dict(
                        id=identifier,
                        question=ticket.question,
                        answer=ticket.answer,
                        expires=ticket.expires_ms,
                    )
                )
        return rows

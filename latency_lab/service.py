"""Private ASGI harness. Only the authenticated local client can select a generated case."""

import asyncio
import secrets
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request

from cache_lab.scope import Context, make_scope
from gateway.contracts import Chat, Message, Principal

from .flight import Capacity, Deadline, SingleFlight, Unavailable, flight_key
from .lease import Lease
from .probe import Shadow

ALICE = Principal(tenant="campus", app="lab", subject="alice", authz_epoch=1)
BOB = Principal(tenant="campus", app="lab", subject="bob", authz_epoch=1)
CONTEXT = Context("fixture", "receipt-v1")


def fixture(i):
    return Chat(
        model="demo",
        temperature=0.0,
        messages=[
            Message(role="system", content="Return a synthetic receipt for a read-only exercise."),
            Message(
                role="user",
                content=f"How many items are on the packing list for shipment number {i}?",
            ),
        ],
    )


@dataclass(frozen=True)
class Job:
    principal: Principal
    chat: Chat
    context: Context
    # Only the trusted harness can assert this. Sharing is disabled by default.
    replay_safe: bool = False


class Stub:
    """The only upstream in this lab. A receipt uniquely identifies one dispatch."""

    def __init__(self, ms=20, gate: Callable | None = None):
        self.ms = ms
        self.gate = gate
        self.calls = 0

    async def __call__(self) -> UUID:
        self.calls += 1
        if self.gate:
            await self.gate()
        await asyncio.sleep(self.ms / 1000)
        return uuid4()


class Worker:
    def __init__(
        self,
        secret,
        stub,
        *,
        shared=True,
        shadow: Shadow | None = None,
        lease: Lease | None = None,
        work_s=3.0,
    ):
        if not shared and lease is not None:
            raise ValueError("Leases require local coordination")
        self.secret, self.stub = secret, stub
        self.shared, self.shadow, self.lease = shared, shadow, lease
        self.local = SingleFlight(work_s=work_s)

    def identify(self, job):
        scope = make_scope(self.secret, job.principal, job.chat, job.context)
        space = self.shadow.index.space.tag if self.shadow else "no-probe"
        return scope, flight_key(self.secret, scope, space, job.chat.question)

    async def request(self, job, *, wait_s=3.5) -> UUID:
        if job.chat.stream:
            raise ValueError("Streaming is outside this experiment")
        if not job.replay_safe or job.chat.temperature != 0:
            return await self.stub()
        if not self.shared and not self.shadow:
            return await self.stub()

        scope, key = self.identify(job)
        question = job.chat.question

        async def generate():
            # The winner probes after election. Followers need neither embedding nor KNN.
            if self.shadow:
                await self.shadow.check(key, scope, question)
            return await self.stub()

        async def coordinate():
            if self.lease:
                return await self.lease.run(key, generate)
            return await generate()

        if not self.shared:
            return await generate()
        return await self.local.run(key, coordinate, wait_s=wait_s)


@asynccontextmanager
async def client(worker):
    # This app has no public listener, arbitrary prompts, tenant switch or real providers.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    bearer = "Bearer " + secrets.token_urlsafe(24)

    @app.post("/fixture/{case}")
    async def submit(case: int, request: Request):
        if not secrets.compare_digest(
            request.headers.get("Authorization", "").encode(), bearer.encode()
        ):
            raise HTTPException(401)
        if not 0 <= case <= 1_000_000_000:
            raise HTTPException(400)
        try:
            result = await worker.request(Job(ALICE, fixture(case), CONTEXT, True))
        except Capacity:
            raise HTTPException(429) from None
        except Deadline:
            raise HTTPException(504) from None
        except Unavailable:
            raise HTTPException(503) from None
        return {"request": uuid4().hex, "receipt": result.hex}

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://lab",
            headers={"Authorization": bearer},
        ) as http:
            yield http
    finally:
        await worker.local.close()

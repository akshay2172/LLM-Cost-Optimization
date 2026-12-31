"""Authenticated console. No prompt, completion, or upstream credentials in telemetry."""

import asyncio
import hashlib
import os
import secrets
import time
from collections import defaultdict, deque
from contextlib import AsyncExitStack
from dataclasses import asdict
from typing import Annotated, Literal

from fastapi import Depends, Query, Request
from pydantic import BaseModel, Field

from .providers import Failure


def digest(token):
    return hashlib.sha256(token.encode()).digest()


class Approval(BaseModel, extra="forbid"):
    answer: str = Field(min_length=1, max_length=16000)


class Grant(BaseModel, extra="forbid"):
    alias: str
    minutes: int = Field(ge=1, le=1440, strict=True)


class Console:
    def __init__(self, keys, deployments, admin_key, accounting):
        if admin_key is not None and admin_key not in keys:
            raise ValueError("Console admin must be a configured gateway key")
        self.registry = {digest(k): p for k, p in keys.items()}
        self.admin = digest(admin_key) if admin_key else None
        self.deployments = deployments
        self.accounting = bool(accounting)
        self.history = defaultdict(lambda: deque(maxlen=200))
        self.grants = {}
        self.resources = AsyncExitStack()
        self.lock = asyncio.Lock()
        self.lab = None

    def prune(self):
        now = time.time()
        self.grants = {k: v for k, v in self.grants.items() if v["expires"] > now}

    def authenticate(self, request, token):
        key = digest(token)
        principal = self.registry.get(key)
        state = request.state
        state.admin = key == self.admin
        state.allowed_alias = None
        if principal is None:
            self.prune()
            if key not in self.grants:
                raise Failure(401, "invalid_credentials")
            if request.scope["route"].path != "/v1/chat/completions":
                raise Failure(403, "chat_only")
            principal = self.registry[self.admin]
            state.allowed_alias = self.grants[key]["alias"]
        state.principal = principal
        return principal

    def record(self, state, record):
        meter = state.get("meter")
        lines = meter.lines if meter else []
        amounts = [line.usd for line in lines]
        price = (
            str(sum(amounts))
            if amounts and None not in amounts
            else ("0" if record["cache"] in ("exact", "semantic") else None)
        )
        self.history[state["principal"]].appendleft(
            dict(
                record,
                at=int(time.time() * 1000),
                alias=state.get("alias"),
                model=state.get("model"),
                usd=price,
            )
        )

    def register(self, app, authenticate):
        User = Annotated[object, Depends(authenticate)]

        def require_admin(request: Request, user: User):
            if not request.state.admin:
                raise Failure(403, "admin_required")
            return user

        Admin = Annotated[object, Depends(require_admin)]

        @app.get("/console/session")
        async def session(request: Request, user: User):
            return dict(
                tenant=user.tenant,
                app=user.app,
                admin=request.state.admin,
                models={
                    k: dict(model=v.model, provider=v.provider) for k, v in self.deployments.items()
                },
                limits=asdict(request.app.state.limiter.limits),
                small_model=app.state.optimizer.options.small.model
                if app.state.optimizer and app.state.optimizer.options.small
                else None,
                live_cache=bool(app.state.optimizer and app.state.optimizer.db),
                accounting=self.accounting,
                ledger=request.state.admin and bool(os.getenv("COST_DATABASE_URL")),
                redis=request.state.admin and bool(os.getenv("REDIS_URL")),
            )

        @app.get("/console/requests")
        async def requests(user: User):
            return list(self.history[user])

        @app.get("/console/ledger")
        def ledger(user: Admin):
            import psycopg

            from costs.postgres import report

            try:
                with psycopg.connect(
                    os.environ["COST_DATABASE_URL"],
                    connect_timeout=3,
                    options="-c statement_timeout=5000 -c default_transaction_read_only=on",
                ) as conn:
                    return report(conn, user.tenant, scenario="live")[-30:]
            except (KeyError, psycopg.Error):
                raise Failure(503, "ledger_unavailable") from None

        @app.post("/console/cache/{identifier}")
        async def approve(identifier: str, payload: Approval, user: Admin):
            if not app.state.optimizer or not app.state.optimizer.db:
                raise Failure(409, "cache_disabled")
            return await app.state.optimizer.approve(user, identifier, payload.answer)

        @app.delete("/console/cache")
        async def clear(user: Admin):
            if not app.state.optimizer:
                raise Failure(409, "cache_disabled")
            app.state.optimizer.clear()
            return {"invalidated": True}

        @app.get("/console/keys")
        async def keys(user: Admin):
            self.prune()
            return list(self.grants.values())

        @app.post("/console/keys", status_code=201)
        async def issue(payload: Grant, user: Admin):
            self.prune()
            if payload.alias not in self.deployments:
                raise Failure(400, "unknown_model_alias")
            if len(self.grants) >= 20:
                raise Failure(409, "key_limit")
            token = secrets.token_urlsafe(36)
            metadata = dict(
                id=secrets.token_hex(8),
                alias=payload.alias,
                expires=int(time.time()) + 60 * payload.minutes,
            )
            self.grants[digest(token)] = metadata
            return dict(metadata, token=token)

        @app.delete("/console/keys/{identifier}")
        async def revoke(identifier: str, user: Admin):
            for k, v in list(self.grants.items()):
                if v["id"] == identifier:
                    del self.grants[k]
                    return {"revoked": True}
            raise Failure(404, "unknown_key")

        @app.get("/console/replay")
        def replay(
            user: User,
            encoder: Literal["l6", "l3"] = "l6",
            threshold: Annotated[float, Query(ge=0, le=1)] = 0.92,
        ):
            from cache_lab.evaluate import assess
            from cache_lab.evaluate import replay as load
            from routing_lab.evaluate import report

            metrics = assess(load(encoder), "dev", threshold)
            return dict(
                cosine=metrics["chosen_cosine"],
                policy=metrics["learner"],
                arms=report()["dev"]["arms"],
            )

        @app.post("/console/fixtures")
        async def fixtures(
            user: Admin,
            action: Literal["inspect", "seed", "invalidate", "quarantine"],
            entry: str = "",
            seconds: Annotated[int, Query(ge=5, le=600)] = 120,
        ):
            from redis.exceptions import RedisError

            from .fixtures import Sandbox

            async with self.lock:
                try:
                    if self.lab is None:
                        self.lab = await Sandbox.open(self.resources, user)
                    return await self.lab.run(action, entry, seconds)
                except (RedisError, OSError, ValueError, KeyError):
                    raise Failure(503, "lab_unavailable") from None

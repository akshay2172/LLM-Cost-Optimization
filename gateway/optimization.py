"""Opt-in live optimization. No arbitrary provider response is automatically trusted."""

import asyncio
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from weakref import WeakValueDictionary

from redis.asyncio import Redis
from redis.exceptions import RedisError

from cache_lab.policy import intent, valid_response
from cache_lab.scope import Context, make_scope
from routing_lab.policy import expected

from .contracts import Reply
from .exchange import exchange
from .providers import Deployment, Failure


@dataclass(frozen=True)
class Options:
    reference: str
    small: Deployment | None = None
    redis_url: str | None = None
    ttl: int = 300

    @classmethod
    def configured(cls, deployments):
        if "openrouter" not in deployments:
            return None
        model = os.getenv("GATEWAY_SMALL_MODEL")
        if model and not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,256}", model):
            raise ValueError("Invalid GATEWAY_SMALL_MODEL")
        small = Deployment("openrouter", model, deployments["openrouter"].key) if model else None
        return cls(
            "openrouter", small, os.getenv("REDIS_URL"), int(os.getenv("GATEWAY_CACHE_TTL", "300"))
        )


def tag(secret, *parts):
    return hmac.digest(
        secret, json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode(), "sha256"
    ).hex()


class Optimizer:
    def __init__(self, options, reference):
        if not 1 <= options.ttl <= 3600 or reference.provider == "demo":
            raise ValueError("Use a real reference and TTL between 1 and 3600 seconds")
        if options.small and options.small.provider != reference.provider:
            raise ValueError("Automatic routes must stay with the same provider")
        self.options = options
        self.reference = reference
        self.secret = secrets.token_bytes(32)
        self.db = (
            Redis.from_url(options.redis_url, socket_timeout=0.08, socket_connect_timeout=0.08)
            if options.redis_url
            else None
        )
        self.pending = {}
        self.locks = WeakValueDictionary()

    def clear(self):
        # Rotate both the key namespace and the signing key, including in-flight writes.
        self.secret = secrets.token_bytes(32)
        self.pending.clear()

    def key(self, secret, state, chat, deployment):
        scope = make_scope(
            secret, state.principal, chat, Context(deployment.provider, deployment.model)
        )
        # A closed grammar maps supported paraphrases to a single intent. Other
        # questions have distinct exact keys, even if they differ by a single byte.
        topic = intent(chat.question)
        return "relay:v1:" + tag(
            secret, scope.owner, scope.context, topic is not None, topic or chat.question
        )

    async def read(self, secret, key, question):
        try:
            async with asyncio.timeout(0.1):
                raw = await self.db.get(key)
            if not raw:
                return None
            signature, body = raw.split(b".", 1)
            if not hmac.compare_digest(
                signature, hmac.digest(secret, key.encode() + body, "sha256").hex().encode()
            ):
                return None
            fingerprint, answer, expires = json.loads(body)
            if expires <= time.time() or self.secret != secret:
                return None
            status = "exact" if tag(secret, question) == fingerprint else "semantic"
            return status, Reply(answer, "stop", None)
        except (ValueError, TypeError, RecursionError):
            return None

    async def write(self, secret, key, fingerprint, answer):
        body = json.dumps([fingerprint, answer, time.time() + self.options.ttl]).encode()
        signature = hmac.digest(secret, key.encode() + body, "sha256").hex().encode()
        try:
            async with asyncio.timeout(0.1):
                return await self.db.set(key, signature + b"." + body, ex=self.options.ttl)
        except (RedisError, TimeoutError, OSError):
            return False

    async def approve(self, user, identifier, answer):
        item = self.pending.get(identifier)
        if (
            not item
            or item[0] != user
            or item[1] < time.monotonic()
            or item[4] != tag(self.secret, answer)
        ):
            raise Failure(409, "review_expired_or_mismatched")
        secret = self.secret
        if not await self.write(secret, item[2], item[3], answer):
            raise Failure(503, "cache_unavailable")
        self.pending.pop(identifier, None)
        if secret != self.secret:
            raise Failure(409, "scope_invalidated")
        return {"approved": True}

    def route(self, meter, target):
        small = self.options.small
        if (
            self.reference.model.endswith(":free")
            or target is None
            or not small
            or not meter
            or not meter.rate
        ):
            return self.reference
        card = meter.book.find(small.provider, small.model, meter.started)
        base = meter.rate
        if card and card.input < base.input and card.output < base.output:
            return small
        return self.reference

    async def run(self, client, chat, limiter, tenant, meter, emit, state):
        # History, system instructions, custom sampling and delegated keys bypass reuse.
        if len(chat.messages) != 1 or chat.temperature not in (None, 0) or state.allowed_alias:
            state.route = "reference_context"
            return await exchange(client, self.reference, chat, limiter, tenant, meter, emit, state)
        target = expected(chat.question)
        selected = self.route(meter, target)
        secret = self.secret
        key = self.key(secret, state, chat, selected)
        # Serialize only machine-verifiable fills. Never share an unreviewed generation.
        lock = (
            self.locks.setdefault(key, asyncio.Lock())
            if target is not None and self.db
            else asyncio.Lock()
        )
        try:
            async with asyncio.timeout(limiter.limits.deadline_s):
                async with lock:
                    return await self.execute(
                        client,
                        chat,
                        limiter,
                        tenant,
                        meter,
                        emit,
                        state,
                        target,
                        selected,
                        secret,
                        key,
                    )
        except TimeoutError:
            raise Failure(504, "optimization_timeout") from None

    async def execute(
        self, client, chat, limiter, tenant, meter, emit, state, target, selected, secret, key
    ):
        cache_available = False
        if self.db:
            try:
                hit = await self.read(secret, key, chat.question)
                cache_available = True
            except (RedisError, OSError, TimeoutError):
                hit = None
            if hit:
                state.cache, reply = hit
                state.route = "cache"
                state.model = selected.model
                state.attempts = 0
                if meter:
                    await meter.hit(state.cache)
                if emit:
                    await emit(reply.text)
                return reply
            state.cache = "miss" if cache_available else "bypass"
            if meter:
                meter.cache = state.cache
        state.reviewable = bool(cache_available and state.admin and target is None)
        previous = 0
        if selected != self.reference:
            state.model = selected.model
            state.route = "verified_small"
            meter.switch(selected)
            # No small-model output is streamed before it has been checked.
            buffered = chat.model_copy(update={"stream": False, "stream_options": None})
            try:
                reply = await exchange(
                    client, selected, buffered, limiter, tenant, meter, state=state
                )
            except Failure as exc:
                if exc.code not in {
                    "provider_rate_limit",
                    "provider_unavailable",
                    "invalid_upstream_response",
                    "gateway_busy",
                    "gateway_rate_limit",
                }:
                    raise
                reply = None
            if reply and reply.finish == "stop" and reply.text.strip() == target:
                if cache_available:
                    await self.write(secret, key, tag(secret, chat.question), reply.text)
                if emit:
                    await emit(reply.text)
                return reply
            meter.end_attempt("truncated" if reply and reply.finish == "length" else "failed")
            previous = getattr(state, "attempts", 0)
            state.attempts = 0
            state.route = "reference_fallback"
            meter.switch(self.reference)
        else:
            state.route = "reference"
        state.model = self.reference.model
        parts = []
        size = 0

        async def capture(text):
            nonlocal size
            size += len(text)
            if size <= 16000:
                parts.append(text)
            await emit(text)

        try:
            reply = await exchange(
                client,
                self.reference,
                chat,
                limiter,
                tenant,
                meter,
                capture if emit else None,
                state,
            )
        finally:
            if previous:
                state.attempts = previous + getattr(state, "attempts", 0)
        answer = ("".join(parts) if size <= 16000 else "") if emit else reply.text
        if (
            cache_available
            and self.secret == secret
            and selected == self.reference
            and valid_response(question=chat.question, answer=answer, finish=reply.finish)
        ):
            fingerprint = tag(secret, chat.question)
            if target is not None:
                if answer.strip() == target:
                    await self.write(secret, key, fingerprint, answer)
            elif state.admin:
                # Only digests are retained. A matching admin confirmation is required to publish.
                if len(self.pending) >= 128:
                    self.pending.pop(next(iter(self.pending)))
                self.pending[state.request_id] = (
                    state.principal,
                    time.monotonic() + 120,
                    key,
                    fingerprint,
                    tag(secret, answer),
                )
        return reply


async def dispatch(client, deployment, chat, limiter, tenant, meter=None, emit=None, state=None):
    if getattr(state, "optimizer", None):
        return await state.optimizer.run(client, chat, limiter, tenant, meter, emit, state)
    return await exchange(client, deployment, chat, limiter, tenant, meter, emit, state)

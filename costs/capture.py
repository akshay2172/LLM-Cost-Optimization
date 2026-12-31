"""Capture a bounded set of billing fields while the provider adapter has the reply."""

import asyncio
import logging
import os
import time
from datetime import UTC, datetime
from uuid import UUID

from .ledger import Book, Event, Line, Tokens
from .outbox import Outbox

log = logging.getLogger("uvicorn.error")


def count(data, key):
    n = data.get(key, 0)
    if type(n) is not int or not 0 <= n <= 2_000_000_000:
        raise ValueError("Invalid subcount")
    return n


def usage(provider, body):
    """No guessing on malformed counts or unsupported billing dimensions."""
    try:
        if provider in ("openai", "openrouter"):
            raw = body["usage"]
            parts = raw.get("prompt_tokens_details")
            if parts is None:
                parts = {}
            details = raw.get("completion_tokens_details")
            if details is not None and (
                not isinstance(details, dict) or count(details, "audio_tokens")
            ):
                return None
            if not isinstance(parts, dict) or any(
                count(parts, k) for k in ("audio_tokens", "image_tokens", "cache_write_tokens")
            ):
                return None
            return Tokens(
                input=raw["prompt_tokens"],
                output=raw["completion_tokens"],
                read=count(parts, "cached_tokens"),
            )
        if provider == "anthropic":
            raw = body["usage"]
            read = count(raw, "cache_read_input_tokens")
            write = count(raw, "cache_creation_input_tokens")
            return Tokens(
                input=count_required(raw, "input_tokens") + read + write,
                output=raw["output_tokens"],
                read=read,
                write=write,
            )
        if provider == "gemini":
            raw = body["usageMetadata"]
            if count(raw, "toolUsePromptTokenCount"):
                return None
            return Tokens(
                input=raw["promptTokenCount"],
                read=count(raw, "cachedContentTokenCount"),
                output=count_required(raw, "candidatesTokenCount")
                + count(raw, "thoughtsTokenCount"),
            )
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return None


def count_required(data, key):
    if key not in data:
        raise ValueError("Missing required count")
    return count(data, key)


class Accounting:
    def __init__(self, outbox, book):
        self.outbox = outbox
        self.book = book

    @classmethod
    def configured(cls):
        path = os.getenv("GATEWAY_COST_OUTBOX")
        rates = os.getenv("GATEWAY_COST_RATES")
        if rates and not path:
            raise ValueError("Configure an outbox before enabling prices")
        if not path:
            return None
        return cls(Outbox(path, create=True), Book.read(rates) if rates else Book())


class Meter:
    """One durable request reservation, with a separate line per dispatched attempt."""

    def __init__(self, accounting, request_id, principal, deployment):
        self.cache = "bypass"
        self.book = accounting.book
        self.rerouted = False
        self.outbox = accounting.outbox
        self.request_id = UUID(request_id)
        self.started = datetime.now(UTC)
        self.tenant, self.app = principal.tenant, principal.app
        self.provider, self.model = deployment.provider, deployment.model
        self.rate = accounting.book.find(self.provider, self.model, self.started)
        self.card = self.rate
        self.lines = []
        self.running = False
        self.tokens = None
        self.dispatched = False
        self.clock = time.monotonic()

    async def _reserve(self):
        from gateway.providers import Failure

        job = asyncio.create_task(
            asyncio.to_thread(
                self.outbox.reserve,
                self.request_id,
                self.tenant,
                self.app,
                self.started,
                self.provider,
                self.model,
            )
        )
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            # The SQLite worker keeps running after its caller disconnects. Only discard
            # our own successful reservation while dispatch is still impossible.
            try:
                await job
                await asyncio.to_thread(
                    self.outbox.discard_undispatched,
                    self.request_id,
                    self.tenant,
                    self.app,
                    self.started,
                )
            except Exception:
                log.error("accounting_reconciliation_required id=%s", self.request_id.hex)
            raise
        except Exception:
            log.error("accounting_reservation_failed id=%s", self.request_id.hex)
            raise Failure(503, "accounting_unavailable") from None
        self.dispatched = True

    def switch(self, deployment):
        self.rerouted = True
        self.provider, self.model = deployment.provider, deployment.model
        self.rate = self.book.find(self.provider, self.model, self.started)
        self.card = self.rate

    async def hit(self, kind):
        await self._reserve()
        self.cache = kind

    async def start(self):
        if not self.dispatched:
            await self._reserve()
        if self.running:
            raise RuntimeError("Previous attempt not closed")
        self.tokens = None
        self.card = self.rate
        self.running = True
        self.call_start = time.monotonic()

    def observe(self, body):
        self.tokens = usage(self.provider, body)
        self.check_model(body)

    def check_model(self, body):
        # A provider-reported revision that contradicts the configured deployment
        # invalidates the price match. Do not persist untrusted model strings.
        name = "modelVersion" if self.provider == "gemini" else "model"
        if isinstance(body, dict) and name in body and body[name] != self.model:
            self.card = None

    def end_attempt(self, status):
        if not self.running:
            return
        self.running = False
        if self.provider != "demo":
            self.lines.append(
                Line(
                    provider=self.provider,
                    model=self.model,
                    outcome=status,
                    usage=self.tokens,
                    source="provider" if self.tokens else "missing",
                    card=self.card,
                    duration_ms=round((time.monotonic() - self.call_start) * 1000),
                )
            )

    async def finish(self, finish):
        if not self.dispatched:
            return
        try:
            demo = self.provider == "demo"
            status = "demo" if demo else {"stop": "ok", "length": "truncated"}.get(finish, "failed")
            now = time.monotonic()
            self.end_attempt(status)
            hit = self.cache in ("exact", "semantic")
            if hit:
                status = "ok"
            baseline = self.lines[-1] if status == "ok" and not hit and not self.rerouted else None
            # A retried request has no directly observed one-call reference.
            # Use the final successful attempt as a labelled estimate for the full prompt.
            multiple = len(self.lines) > 1
            method = ("estimated" if multiple else "observed") if baseline else "no_credit"
            if not baseline and status == "ok":
                method = "missing"
            event = Event(
                cache=self.cache,
                tenant=self.tenant,
                app=self.app,
                request_id=self.request_id,
                scenario="live",
                started=self.started,
                status=status,
                method=method,
                baseline=baseline,
                routed_full=None if multiple else baseline,
                attempts=tuple(self.lines),
                elapsed_ms=round((now - self.clock) * 1000),
            )
            await asyncio.to_thread(self.outbox.finish, event)
        except Exception:
            # The reservation remains pending. Do not turn a paid response into a client retry.
            log.error("accounting_reconciliation_required id=%s", self.request_id.hex)

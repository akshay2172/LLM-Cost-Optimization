"""Shared provider dispatch for buffered and streamed output."""

import asyncio
import json

import httpx

from .contracts import Reply
from .limits import delay_for, retry_after
from .providers import Failure, _parse, wire
from .sse import MAX_BODY
from .streaming import consume


async def read_json(response, limit=MAX_BODY):
    content = bytearray()
    async for block in response.aiter_bytes():
        if len(content) + len(block) > limit:
            return None
        content.extend(block)
    try:
        return json.loads(content)
    except (ValueError, RecursionError):
        return None


def hard_rejection(data):
    if not isinstance(data, dict):
        return True
    if "usage" in data or "usageMetadata" in data:
        return True
    error = data.get("error")
    if not isinstance(error, dict):
        return True
    # Do not retry ambiguous 429 responses or exhausted balances.
    labels = [error.get(k) for k in ("type", "code", "status")]
    if any(
        s
        in (
            "insufficient_quota",
            "billing_hard_limit_reached",
            "billing_error",
            "quota_exceeded",
            "credit_balance_too_low",
        )
        for s in labels
    ):
        return True
    return not any(
        s in ("rate_limit_exceeded", "rate_limit_error", "RESOURCE_EXHAUSTED") for s in labels
    )


def failure(status, hint):
    if status == 429:
        return Failure(429, "provider_rate_limit", hint)
    if status in (400, 413, 422):
        return Failure(400, "provider_rejected_request")
    if status in (503, 529):
        return Failure(503, "provider_unavailable", hint)
    if status in (401, 403):
        return Failure(502, "provider_authentication_failed")
    return Failure(502, "upstream_error")


async def exchange(client, deployment, chat, limiter, tenant, meter=None, emit=None, state=None):
    """Only an explicit HTTP refusal can reach the backoff path. Never retry a stream."""
    if chat.stream != (emit is not None):
        raise ValueError("Mismatched output mode")
    demo = deployment.provider == "demo"
    if not demo:
        url, headers, body = wire(deployment, chat)
    limits = limiter.limits
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limits.deadline_s
    try:
        async with asyncio.timeout_at(deadline):
            for attempt in range(1, limits.attempts + 1):
                with limiter.slot(tenant, deployment):
                    if meter:
                        await meter.start()
                    if state is not None:
                        state.attempts = attempt
                    if demo:
                        parts = ("Demo response. ", "No LLM ", "was called.")
                        if emit:
                            for part in parts:
                                await emit(part)
                                await asyncio.sleep(0)
                        return Reply("".join(parts), "stop")

                    async with client.stream("POST", url, headers=headers, json=body) as response:
                        if response.is_success:
                            if emit:
                                return await consume(deployment.provider, response, emit, meter)
                            data = await read_json(response)
                            if meter:
                                meter.observe(data)
                            try:
                                return _parse(deployment.provider, data)
                            except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                                raise Failure(502, "invalid_upstream_response") from None
                        data = await read_json(response, limit=65536)
                        if meter:
                            meter.observe(data)
                        hint = retry_after(response.headers.get("retry-after"))
                        exc = failure(response.status_code, str(hint) if hint is not None else None)
                        if response.status_code != 429 or hard_rejection(data):
                            raise exc
                        delay = delay_for(attempt, hint, deadline - loop.time(), limits)
                        if delay is None:
                            raise exc
                        if meter:
                            meter.end_attempt("rejected")
                # No connection and no in-flight slot are held during backoff.
                await asyncio.sleep(delay)
    except (httpx.TimeoutException, TimeoutError):
        raise Failure(504, "provider_timeout") from None
    except httpx.RequestError:
        raise Failure(502, "provider_unreachable") from None
    raise AssertionError("Exhausted without a final attempt")

"""Drive the real ASGI application with a scripted HTTPX transport and a local outbox."""

import secrets
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from costs.capture import Accounting
from costs.ledger import Book
from costs.outbox import Outbox
from gateway.api import create_app
from gateway.contracts import Principal
from gateway.limits import Limits
from gateway.providers import DEMO, Deployment

from .fixtures import RATE, decode, event, openai, response, transcript

PATH = "/v1/chat/completions"
PRINCIPAL = Principal(tenant="lab", app="test", subject="reader", authz_epoch=1)
DEPLOYMENTS = {
    name: Deployment(name, "fixture-v1", "fixture-only")
    for name in ("openai", "anthropic", "gemini")
} | {"demo": DEMO}


def body(provider, *, with_usage=True):
    result = {
        "model": provider,
        "stream": True,
        "messages": [{"role": "user", "content": "Private test question"}],
    }
    if with_usage:
        result["stream_options"] = {"include_usage": True}
    return result


@asynccontextmanager
async def session(handler, box=None, limits=None, book=None):
    token = secrets.token_urlsafe(32)
    app = create_app(
        {token: PRINCIPAL},
        DEPLOYMENTS,
        httpx.MockTransport(handler),
        limits=limits,
        accounting=Accounting(box, book or Book()) if box else None,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://demo",
            headers={"Authorization": "Bearer " + token},
            trust_env=False,
        ) as http,
    ):
        yield http


def examples():
    for provider in ("openai", "anthropic", "gemini"):
        yield provider, provider, [response(transcript(provider))]
    yield "length", "anthropic", [response(transcript("anthropic", length=True))]
    yield "no_usage", "openai", [response(transcript("openai", usage=False))]
    yield (
        "before_text",
        "gemini",
        [response([event({"promptFeedback": {"blockReason": "SAFETY"}})])],
    )
    yield (
        "after_text",
        "openai",
        [response([openai({"content": "Partial"}), event({"error": {"code": "bad"}})])],
    )
    yield "cut_short", "openai", [response(transcript("openai")[:-2])]
    yield (
        "retry",
        "openai",
        [
            httpx.Response(429, json=RATE, headers={"retry-after": "0"}),
            response(transcript("openai")),
        ],
    )
    yield (
        "long_wait",
        "anthropic",
        [
            httpx.Response(
                429, json={"error": {"type": "rate_limit_error"}}, headers={"retry-after": "30"}
            )
        ],
    )


async def run():
    rows = {}
    with tempfile.TemporaryDirectory() as temp:
        for name, provider, script in examples():
            box = Outbox(Path(temp) / f"{name}.sqlite3", create=True)
            queue = iter(script)
            async with session(lambda _, q=queue: next(q), box, Limits(attempts=2)) as http:
                result = await http.post(PATH, json=body(provider))
            if result.headers["content-type"].startswith("text/event-stream"):
                msgs = decode(result.text)
                last = msgs[-1]
                terminal = "done" if last == "[DONE]" else last["error"]["code"]
            else:
                terminal = result.json()["error"]["code"]
            (stored,) = box.batch(1)
            if stored.request_id.hex != result.headers["x-request-id"]:
                raise RuntimeError("Mismatched delivery and accounting IDs")
            tokens = stored.attempts[-1].usage
            rows[name] = {
                "http": result.status_code,
                "terminal": terminal,
                "ledger": stored.status,
                "attempts": len(stored.attempts),
                "input": tokens.input if tokens else None,
                "output": tokens.output if tokens else None,
                "missing_usage": sum(line.usage is None for line in stored.attempts),
            }
    return rows

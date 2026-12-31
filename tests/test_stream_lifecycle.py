"""Exercise the ASGI cancellation boundary and a real loopback client."""

import asyncio
import json
import secrets
import socket

import httpx
import pytest
import uvicorn

from costs.capture import Accounting
from costs.ledger import Book
from costs.outbox import Outbox
from gateway.api import create_app
from gateway.limits import Limits
from stream_lab.fixtures import TYPED, content, decode, openai, transcript
from stream_lab.replay import DEPLOYMENTS, PATH, PRINCIPAL, body, session

pytestmark = pytest.mark.anyio


class Waiting(httpx.AsyncByteStream):
    def __init__(self, timing):
        self.timing = timing
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()

    async def __aiter__(self):
        if self.timing == "after_usage":
            for frame in transcript("openai")[:-1]:
                yield frame
        elif self.timing == "after_text":
            yield openai({"content": "first"})
        self.blocked.set()
        await self.release.wait()
        for frame in transcript("openai")[-3:]:
            yield frame

    async def aclose(self):
        self.closed.set()

    def response(self, req):
        return httpx.Response(200, headers=TYPED, stream=self)


@pytest.fixture
def box(tmp_path):
    return Outbox(tmp_path / "meter.db", create=True)


def make_app(handler, box):
    token = secrets.token_urlsafe(32)
    app = create_app(
        {token: PRINCIPAL},
        DEPLOYMENTS,
        httpx.MockTransport(handler),
        accounting=Accounting(box, Book()),
        limits=Limits(concurrent=1, attempts=2),
    )
    return app, "Bearer " + token


async def asgi_driver(app, credential, send, recv):
    await recv.put({"type": "http.request", "body": json.dumps(body("openai")).encode()})
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": PATH,
        "query_string": b"",
        "client": ("127.0.0.1", 1000),
        "server": ("test", 80),
        "headers": [
            (b"authorization", credential.encode()),
            (b"content-type", b"application/json"),
        ],
    }
    await app(scope, recv.get, send)


@pytest.mark.parametrize(
    "timing", ["before_text", "after_text", "after_usage", "broken_pipe", "connecting"]
)
async def test_disconnect_or_failed_send(timing, box):
    upstream = Waiting("after_text" if timing == "broken_pipe" else timing)
    recv, sent = asyncio.Queue(), []

    async def send(message):
        if timing == "broken_pipe" and message["type"] == "http.response.body":
            raise BrokenPipeError()
        sent.append(message)

    async def handler(req):
        if timing == "connecting":
            upstream.blocked.set()
            try:
                await upstream.release.wait()
            finally:
                upstream.closed.set()
        return upstream.response(req)

    app, auth = make_app(handler, box)
    async with asyncio.timeout(5), app.router.lifespan_context(app):
        task = asyncio.create_task(asgi_driver(app, auth, send, recv))
        if timing != "broken_pipe":
            await upstream.blocked.wait()
            await recv.put({"type": "http.disconnect"})
        await task
        assert not any(app.state.limiter.active.values())
        assert upstream.closed.is_set()
        if timing in {"before_text", "connecting"}:
            assert not sent
        else:
            assert sent[0]["status"] == 200
        assert all(b"[DONE]" not in m.get("body", b"") for m in sent)
    (e,) = box.batch(1)
    assert e.status == "failed" and e.method == "no_credit"
    (line,) = e.attempts
    assert (line.usage is not None) == (timing == "after_usage")


@pytest.mark.parametrize("timing", ["before_text", "after_text"])
async def test_total_deadline_also_covers_idle_provider(timing, box):
    upstream = Waiting(timing)
    async with session(upstream.response, box, Limits(deadline_s=0.25, attempts=3)) as http:
        r = await http.post(PATH, json=body("openai"))
    assert upstream.closed.is_set() and "[DONE]" not in r.text
    assert r.status_code == (504 if timing == "before_text" else 200)
    assert "provider_timeout" in r.text
    (entry,) = box.batch(1)
    assert len(entry.attempts) == 1 and entry.status == "failed"


@pytest.mark.parametrize("abort", [False, True])
async def test_real_http_first_delta_before_upstream_finishes_and_client_abort(abort, box):
    # ASGITransport buffers responses, so run a real HTTP server on an ephemeral loopback port.
    upstream = Waiting("after_text")
    app, auth = make_app(upstream.response, box)
    config = uvicorn.Config(
        app,
        log_config=None,
        access_log=False,
        lifespan="on",
        ws="none",
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(6), httpx.AsyncClient(trust_env=False) as http:
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("server exited before startup")
                    await asyncio.sleep(0.01)
                async with http.stream(
                    "POST", origin + PATH, json=body("openai"), headers={"Authorization": auth}
                ) as result:
                    lines = result.aiter_lines()
                    first = await anext(lines)
                    assert result.status_code == 200 and content(decode(first)) == "first"
                    await upstream.blocked.wait()
                    assert not upstream.release.is_set()
                    if not abort:
                        upstream.release.set()
                        tail = decode("\n".join([line async for line in lines]))
                        assert tail[-1] == "[DONE]" and tail[-2]["usage"]["total_tokens"] == 18
                await upstream.closed.wait()
        finally:
            upstream.release.set()
            server.should_exit = True
            await task
    (entry,) = box.batch(1)
    assert entry.status == ("failed" if abort else "ok")
    assert len(entry.attempts) == 1


async def test_cancelling_during_outbox_preflight_leaves_no_phantom_charge(box, monkeypatch):
    import threading
    from uuid import uuid4

    from costs.capture import Meter

    reserve = box.reserve
    reached = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    meter = Meter(Accounting(box, Book()), uuid4().hex, PRINCIPAL, DEPLOYMENTS["openai"])

    def blocked(*args):
        reserve(*args)
        loop.call_soon_threadsafe(reached.set)
        assert release.wait(5)

    monkeypatch.setattr(box, "reserve", blocked)
    async with asyncio.timeout(5):
        preflight = asyncio.create_task(meter.start())
        try:
            await reached.wait()
            assert box.status()["pending"] == 1
            preflight.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await preflight
    await meter.finish(None)
    assert box.status() == {"ready": 0, "pending": 0}


async def test_client_aborts_during_backoff(box, monkeypatch):
    from gateway import exchange
    from stream_lab.fixtures import RATE

    sleeping = asyncio.Event()
    recv = asyncio.Queue()
    sent = []
    calls = []

    async def send(message):
        sent.append(message)

    def pause(*_):
        sleeping.set()
        return 5

    def handler(req):
        calls.append(req)
        return httpx.Response(429, json=RATE, headers={"retry-after": "1"})

    monkeypatch.setattr(exchange, "delay_for", pause)
    app, auth = make_app(handler, box)
    async with asyncio.timeout(3), app.router.lifespan_context(app):
        task = asyncio.create_task(asgi_driver(app, auth, send, recv))
        await sleeping.wait()
        assert not any(app.state.limiter.active.values())
        await recv.put({"type": "http.disconnect"})
        await task
    assert len(calls) == 1 and sent == []
    (entry,) = box.batch(2)
    (line,) = entry.attempts
    assert entry.status == "failed" and line.outcome == "rejected"

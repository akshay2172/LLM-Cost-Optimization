import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest

from costs.capture import Accounting
from costs.ledger import Book, Card
from costs.outbox import Outbox
from gateway.api import create_app
from gateway.contracts import Principal
from gateway.providers import DEMO, Deployment

pytestmark = pytest.mark.anyio
TOKEN = "t" * 36
HEADERS = {"Authorization": f"Bearer {TOKEN}", "X-tenant": "other"}
USER = Principal(tenant="ours", app="myapp", subject="private identity", authz_epoch=1)
DEP = Deployment("openai", "model-v1", "private provider key")
MODEL = {"openai": DEP, "demo": DEMO, "anthropic": Deployment("anthropic", "demo")}
URL = "/v1/chat/completions"
BODY = {"model": "openai", "messages": [{"role": "user", "content": "private prompt"}]}
ANSWER = {
    "model": "model-v1",
    "choices": [{"finish_reason": "stop", "message": {"content": "private answer"}}],
    "usage": {
        "prompt_tokens": 100,
        "completion_tokens": 25,
        "prompt_tokens_details": {"cached_tokens": 40},
        "unused": "private usage",
    },
}
CARD = Card(
    provider="openai",
    model="model-v1",
    version="mock-1",
    start=datetime(2000, 1, 1, tzinfo=UTC),
    end=datetime(2099, 1, 1, tzinfo=UTC),
    input="2",
    output="8",
    read="0.25",
)


@pytest.fixture
def box(tmp_path):
    return Outbox(tmp_path / "test.sqlite3", create=True)


@asynccontextmanager
async def service(box, handler):
    app = create_app(
        {TOKEN: USER}, MODEL, httpx.MockTransport(handler), accounting=Accounting(box, Book([CARD]))
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=HEADERS
        ) as client,
    ):
        yield client


async def test_no_postgres_needed_for_http_route(box, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    async with service(box, lambda r: httpx.Response(200, json=ANSWER)) as client:
        res = await client.post(URL, json=BODY)
    reopened = Outbox(box.path)
    (event,) = reopened.batch(1)
    assert res.status_code == 200 and res.headers["x-cache"] == "bypass"
    assert reopened.status() == {"pending": 0, "ready": 1}
    assert (
        event.tenant == "ours"
        and event.app == "myapp"
        and event.request_id.hex == res.headers["x-request-id"]
    )
    assert event.baseline.usd == event.attempts[0].usd == Decimal("0.00033")
    assert "private" not in event.model_dump_json() + caplog.text
    assert TOKEN not in event.model_dump_json() + caplog.text
    assert b"private" not in box.path.read_bytes()
    with pytest.raises(RuntimeError):
        box.finish(event)


async def test_local_preflight_rejections_never_record_calls(box):
    async with service(box, lambda r: pytest.fail("unexpected call")) as client:
        assert (
            await client.post(URL, json=BODY, headers={"Authorization": "invalid"})
        ).status_code == 401
        assert (
            await client.post(URL, json=BODY | {"stream": True, "model": "unknown"})
        ).status_code == 400
        assert (
            await client.post(URL, json=BODY | {"model": "anthropic", "temperature": 0.2})
        ).status_code == 400
        assert (await client.post(URL, json=BODY | {"tenant": "other"})).status_code == 422
    assert box.status() == {"pending": 0, "ready": 0}


async def test_timeout_is_unpriced(box):
    def timed_out(_):
        raise httpx.ReadTimeout("private failure")

    async with service(box, timed_out) as client:
        assert (await client.post(URL, json=BODY)).status_code == 504
    (e,) = box.batch(1)
    assert e.method == "no_credit" and e.attempts[0].usd is None


@pytest.mark.parametrize(
    ("status", "payload", "result", "charged"),
    [
        (200, ANSWER | {"choices": []}, "failed", True),
        (200, ANSWER | {"choices": [{"message": {"refusal": "private"}}]}, "failed", True),
        (
            200,
            ANSWER
            | {"choices": [{"finish_reason": "length", "message": {"content": "truncated"}}]},
            "truncated",
            True,
        ),
        (400, ANSWER, "failed", True),
        (429, {"error": "private"}, "failed", False),
        (200, ANSWER | {"usage": {}}, "ok", False),
        (200, ANSWER | {"model": "different"}, "ok", False),
    ],
)
async def test_account_for_errors_and_model_changes(box, status, payload, result, charged):
    async with service(box, lambda r: httpx.Response(status, json=payload)) as client:
        await client.post(URL, json=BODY)
    (event,) = box.batch(1)
    assert event.status == result
    assert (event.baseline is None) == (result != "ok")
    assert (event.attempts[0].usd is not None) == charged


async def test_local_demo_and_ambiguous_restart(box):
    box.reserve(uuid4(), "ours", "myapp", datetime.now(UTC), "lab", "example")
    async with service(box, lambda r: pytest.fail("unexpected provider")) as client:
        assert (await client.post(URL, json=BODY | {"model": "demo"})).status_code == 200
    assert Outbox(box.path).status() == {"pending": 1, "ready": 1}
    (event,) = box.batch(2)
    assert not event.attempts and event.status == "demo"


@pytest.mark.parametrize("stage", ["reserve", "finish"])
async def test_storage_failures(box, stage, monkeypatch, caplog):
    calls = []

    def fail(*args):
        raise OSError("private path")

    def reply(_):
        calls.append(1)
        return httpx.Response(200, json=ANSWER)

    monkeypatch.setattr(box, stage, fail)
    async with service(box, reply) as client:
        result = await client.post(URL, json=BODY)
    assert "private path" not in caplog.text
    if stage == "reserve":
        assert result.status_code == 503 and calls == []
    else:
        assert result.status_code == 200 and calls == [1]
        assert box.status()["pending"] == 1 and "reconciliation_required" in caplog.text


async def test_parallel_events_are_distinct(box):
    async with service(box, lambda r: httpx.Response(200, json=ANSWER)) as client:
        results = await asyncio.gather(*(client.post(URL, json=BODY) for _ in range(12)))
    assert all(r.status_code == 200 for r in results)
    assert len({r.request_id for r in box.batch(20)}) == 12

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from costs.capture import Accounting
from costs.ledger import Book, Card
from costs.outbox import Outbox
from gateway.api import create_app
from gateway.contracts import Principal
from gateway.optimization import Options
from gateway.providers import Deployment

PRIMARY = Deployment("openrouter", "reference", "test")
SMALL = Deployment("openrouter", "small", "test")
ADMIN = "a" * 48
OTHER = "b" * 48
USER = Principal(tenant="t", subject="user", app="a", authz_epoch=1)
REDIS = os.getenv("REDIS_URL")
live = pytest.mark.skipif(not REDIS, reason="Redis required")


def build(
    tmp_path, *, small="5", reference="5", redis=None, ttl=60, prices=("4", "1"), stop="stop"
):
    calls = []

    def provider(request):
        data = json.loads(request.content)
        model = data["model"]
        calls.append(model)
        result = small if model == "small" else reference
        if isinstance(result, int):
            return httpx.Response(result, json={"error": {"code": result}})
        if data.get("stream"):
            chunks = [
                {"choices": [{"delta": {"content": result}}]},
                {"choices": [{"delta": {}, "finish_reason": stop}]},
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text="".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                + "data: [DONE]\n\n",
            )
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"message": {"content": result}, "finish_reason": stop}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            },
        )

    out = Outbox(tmp_path / "events.db", create=True)
    cards = [
        Card(
            provider="openrouter",
            model=d.model,
            version=d.model,
            input=p,
            output=p,
            start=datetime(2020, 1, 1, tzinfo=UTC),
            end=datetime(2099, 1, 1, tzinfo=UTC),
        )
        for d, p in zip((PRIMARY, SMALL), prices, strict=False)
    ]
    app = create_app(
        {ADMIN: USER, OTHER: USER.model_copy(update={"subject": "other"})},
        {"openrouter": PRIMARY},
        httpx.MockTransport(provider),
        admin_key=ADMIN,
        optimization=Options("openrouter", SMALL, redis, ttl),
        accounting=Accounting(out, Book(cards)),
    )
    return TestClient(app, headers={"Authorization": "Bearer " + ADMIN}), calls, out


def ask(c, q="2+3", *, token=ADMIN, **params):
    return c.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer " + token},
        json={"model": "auto", "messages": [{"role": "user", "content": q}], **params},
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("result", ["5", "WRONG", 503])
def test_small_output_checked_before_delivery(tmp_path, stream, result):
    client, calls, out = build(tmp_path, small=result)
    with client as c:
        r = ask(c, stream=stream)
        assert r.is_success and "WRONG" not in r.text
        assert calls == (["small"] if result == "5" else ["small", "reference"])
        assert r.headers["X-Route"] == ("verified_small" if result == "5" else "reference_fallback")
        assert ("[DONE]" in r.text) if stream else r.json()["model"] == calls[-1]
        assert c.get("/console/requests").json()[0]["attempts"] == len(calls)
        (event,) = out.batch(5)
        assert [line.model for line in event.attempts] == calls and event.method == "missing"


@pytest.mark.parametrize("prices", [("1", "2"), ("0", "0"), ("4",)])
def test_missing_or_noncompetitive_prices(tmp_path, prices):
    client, calls, _ = build(tmp_path, prices=prices)
    with client as c:
        ask(c)
        assert calls == ["reference"]


def test_conservative_and_pinned(tmp_path):
    client, calls, _ = build(tmp_path)
    with client as c:
        ask(c, "2+3 then explain why")
        ask(c, model="openrouter")
        ask(c, temperature=0.7)
        ask(
            c,
            messages=[
                {"role": "system", "content": "Answer in words"},
                {"role": "user", "content": "2+3"},
            ],
        )
        assert calls == ["reference"] * 4


@live
def test_verified_concurrency_and_scope(tmp_path):
    client, calls, out = build(tmp_path, redis=REDIS)
    with client as c, ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(lambda _: ask(c), range(8)))
        assert calls == ["small"]
        assert sum(r.headers["x-cache"] == "exact" for r in replies) == 7
        assert sum(e.hit for e in out.batch(10)) == 7
        assert ask(c, token=OTHER).headers["x-cache"] == "miss"
        assert ask(c, max_tokens=32).headers["x-cache"] == "miss"
        assert ask(c, stream=True).headers["x-cache"] == "miss"
        streamed = ask(c, stream=True)
        assert streamed.headers["x-cache"] == "exact" and "[DONE]" in streamed.text


@live
@pytest.mark.parametrize("stream", [False, True])
def test_review_semantic_and_clear(tmp_path, stream):
    answer = "Reuse responses for equivalent requests."
    client, calls, out = build(tmp_path, redis=REDIS, reference=answer)
    with client as c:

        def send(q):
            return ask(c, q, stream=stream)

        r = send("What is semantic caching?")
        assert r.headers["x-cache"] == "miss"
        url = "/console/cache/" + r.headers["x-request-id"]
        assert c.post(url, json={"answer": "poison"}).status_code == 409
        assert (
            c.post(
                url, json={"answer": answer}, headers={"Authorization": "Bearer " + OTHER}
            ).status_code
            == 403
        )
        assert c.post(url, json={"answer": answer}).is_success
        assert send("Define semantic caching").headers["x-cache"] == "semantic"
        assert send("What is semantic caching?").headers["x-cache"] == "exact"
        assert len(calls) == 1
        assert send("What is not semantic caching?").headers["x-cache"] == "miss"
        assert c.delete("/console/cache").is_success
        assert send("Define semantic caching").headers["x-cache"] == "miss"
        assert [e.cache for e in out.batch(10)] == ["miss", "semantic", "exact", "miss", "miss"]


@live
def test_expiry(tmp_path):
    client, calls, _ = build(tmp_path, redis=REDIS, ttl=1)
    with client as c:
        ask(c)
        time.sleep(1.1)
        assert ask(c).headers["x-cache"] == "miss"
        assert len(calls) == 2


@live
def test_truncation_never_admitted(tmp_path):
    client, calls, _ = build(tmp_path, redis=REDIS, stop="length")
    with client as c:
        for _ in range(2):
            r = ask(c, "Define Redis")
            assert (
                c.post(
                    "/console/cache/" + r.headers["x-request-id"], json={"answer": "5"}
                ).status_code
                == 409
            )
        assert len(calls) == 2


def test_redis_outage_bypasses(tmp_path):
    client, calls, _ = build(tmp_path, redis="redis://127.0.0.1:1/0")
    with client as c:
        r = ask(c)
        assert r.status_code == 200 and r.headers["x-cache"] == "bypass"
        assert calls == ["small"]


@live
def test_tamper_is_a_miss(tmp_path, monkeypatch):
    client, calls, _ = build(tmp_path, redis=REDIS)
    with client as c:
        ask(c)

        async def forged(key):
            return b"bad." + json.dumps(["fingerprint", "unsafe", time.time() + 100]).encode()

        monkeypatch.setattr(c.app.state.optimizer.db, "get", forged)
        r = ask(c)
        assert r.headers["x-cache"] == "miss" and "unsafe" not in r.text
        assert len(calls) == 2

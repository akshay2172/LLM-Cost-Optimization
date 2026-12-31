import json
from contextlib import asynccontextmanager

import httpx
import pytest

from gateway.api import create_app
from gateway.contracts import Principal
from gateway.providers import DEMO, Deployment

pytestmark = pytest.mark.anyio
URL = "/v1/chat/completions"
TOKEN = "test-only-not-a-real-token-" + "x" * 25
AUTH = {"Authorization": f"Bearer {TOKEN}"}
USER = Principal(tenant="school", app="assistant", subject="user", authz_epoch=1)
MESSAGES = [
    {"role": "system", "content": "Keep this private."},
    {"role": "user", "content": "First question"},
    {"role": "assistant", "content": "First answer"},
    {"role": "user", "content": "Private follow-up"},
]
BODY = {"model": "demo", "messages": MESSAGES, "max_tokens": 64}


@asynccontextmanager
async def client(handler=None):
    def reject_unexpected_call(request):
        raise AssertionError("Unexpected outbound request")

    backends = {"demo": DEMO}
    for provider in ("openai", "anthropic", "gemini"):
        backends[provider] = Deployment(provider, "fixed-model", "fixture-only")
    app = create_app(
        {TOKEN: USER}, backends, httpx.MockTransport(handler or reject_unexpected_call)
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        yield http


async def test_demo_bypasses_cache_and_logs_no_content(caplog):
    caplog.set_level("INFO", logger="uvicorn.error")
    async with client() as c:
        assert (await c.get("/healthz")).status_code == 200
        a = await c.post(URL, headers=AUTH, json=BODY)
        b = await c.post(URL, headers=AUTH, json=BODY)
    assert a.status_code == b.status_code == 200
    assert a.headers["x-request-id"] != b.headers["x-request-id"]
    assert a.headers["cache-control"] == "no-store"
    assert a.headers["x-cache"] == b.headers["x-cache"] == "bypass"
    assert a.json()["usage"] is None
    assert "No LLM was called" in a.json()["choices"][0]["message"]["content"]
    assert a.headers["x-request-id"] in caplog.text
    assert "Private follow-up" not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer invalid"}, {"X-Tenant": "school", "X-User": "user"}]
)
async def test_requires_credentials(headers):
    async with client() as c:
        r = await c.post(URL, headers=headers, json=BODY)
    assert r.status_code == 401


@pytest.mark.parametrize(
    ("patch", "status"),
    [
        ({"tenant": "other"}, 422),
        ({"user": "other"}, 422),
        ({"cache": True}, 422),
        ({"tools": []}, 422),
        ({"messages": MESSAGES[:-1]}, 422),
        ({"messages": [MESSAGES[1], MESSAGES[0], MESSAGES[3]]}, 422),
        ({"messages": [{"role": "user", "content": " "}]}, 422),
        ({"max_tokens": -10}, 422),
        ({"temperature": 1.2}, 422),
        ({"stream_options": {"include_usage": True}}, 422),
        ({"model": "auto"}, 400),
        ({"model": "gemini", "temperature": 0.8}, 400),
    ],
)
async def test_unsupported_features_cannot_be_silently_dropped(patch, status):
    async with client() as c:
        r = await c.post(URL, headers=AUTH, json=BODY | patch)
    assert r.status_code == status
    assert "Private follow-up" not in r.text


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini"])
async def test_adapter_contracts_and_repeated_calls(provider):
    calls = []

    def reply(request):
        calls.append(request.url.host)
        body = json.loads(request.content)
        assert TOKEN not in str(request.headers) and "school" not in str(body)
        if provider == "openai":
            assert request.url.host == "api.openai.com"
            assert request.headers["authorization"] == "Bearer fixture-only"
            assert body["messages"] == MESSAGES and body["max_completion_tokens"] == 64
            data = {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        elif provider == "anthropic":
            assert request.url.host == "api.anthropic.com"
            assert request.headers["x-api-key"] == "fixture-only"
            assert body["messages"] == MESSAGES[1:] and body["system"] == MESSAGES[0]["content"]
            assert body["max_tokens"] == 64
            data = {
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 6, "cache_read_input_tokens": 4, "output_tokens": 5},
            }
        else:
            assert request.url.host == "generativelanguage.googleapis.com"
            assert request.headers["x-goog-api-key"] == "fixture-only"
            assert body["contents"][1]["role"] == "model"
            assert body["systemInstruction"]["parts"][0]["text"] == MESSAGES[0]["content"]
            assert body["generationConfig"]["maxOutputTokens"] == 64
            parts = [{"text": "hidden", "thought": True}, {"text": "ok"}]
            data = {
                "candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 3,
                    "thoughtsTokenCount": 2,
                },
            }
        return httpx.Response(200, json=data)

    async with client(reply) as c:
        for _ in range(2):
            response = await c.post(URL, headers=AUTH, json=BODY | {"model": provider})
            assert response.status_code == 200
            data = response.json()
            assert data["choices"][0]["message"]["content"] == "ok"
            assert data["choices"][0]["finish_reason"] == "stop"
            assert data["usage"] == {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            }
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("upstream", "expected"),
    [
        (429, 429),
        (500, 502),
        (401, 502),
        (400, 400),
        ("timeout", 504),
        ("invalid", 502),
        ("malformed", 502),
        ("refusal", 422),
    ],
)
async def test_failures_are_sanitized_and_no_retry(upstream, expected):
    calls = []

    def reply(request):
        calls.append(1)
        if upstream == "timeout":
            raise httpx.ReadTimeout("private data")
        if upstream == "invalid":
            return httpx.Response(200, text="private data")
        if upstream == "malformed":
            return httpx.Response(200, json={"choices": []})
        if upstream == "refusal":
            return httpx.Response(200, json={"choices": [{"message": {"refusal": "private data"}}]})
        return httpx.Response(upstream, text="private data", headers={"Retry-After": "5"})

    async with client(reply) as c:
        result = await c.post(URL, headers=AUTH, json=BODY | {"model": "openai"})
    assert result.status_code == expected and "private data" not in result.text
    assert len(calls) == 1
    if upstream == 429:
        assert result.headers["Retry-After"] == "5"


async def test_truncation_and_unknown_usage_remain_visible():
    def partial(request):
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}]}
        )

    async with client(partial) as c:
        response = await c.post(URL, headers=AUTH, json=BODY | {"model": "openai"})
    assert response.json()["choices"][0]["finish_reason"] == "length"
    assert response.json()["usage"] is None

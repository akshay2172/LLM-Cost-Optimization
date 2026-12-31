import json
import logging
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from costs.ledger import Book, Card
from costs.outbox import Outbox
from gateway.limits import Limits
from gateway.providers import Failure
from gateway.sse import MAX_EVENT, Frame, frames
from stream_lab.fixtures import (
    END,
    PIECES,
    PRIVATE,
    claude,
    content,
    decode,
    event,
    gemini,
    openai,
    response,
    transcript,
)
from stream_lab.replay import PATH, body, run, session

pytestmark = pytest.mark.anyio
PROVIDERS = ["openai", "anthropic", "gemini"]


@pytest.fixture
def box(tmp_path):
    return Outbox(tmp_path / "meter.db", create=True)


def price(provider):
    return Book(
        [
            Card(
                provider=provider,
                model="fixture-v1",
                version="test",
                start=datetime(2000, 1, 1, tzinfo=UTC),
                end=datetime(2100, 1, 1, tzinfo=UTC),
                input="2",
                read="0.5",
                write="3",
                output="8",
            )
        ]
    )


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("length", [False, True])
async def test_adapters_stream_byte_by_byte(provider, length, box, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    raw = response(transcript(provider, length=length), width=1)
    requests = []

    def send(req):
        requests.append(req)
        return raw

    async with session(send, box, book=price(provider)) as http:
        result = await http.post(PATH, json=body(provider))
    (req,) = requests
    sent = json.loads(req.content)
    assert req.headers["accept"] == "text/event-stream"
    if provider == "gemini":
        assert req.url.path.endswith(":streamGenerateContent") and req.url.params["alt"] == "sse"
        assert "stream" not in sent
    else:
        assert sent["stream"] is True
        assert ("stream_options" in sent) == (provider == "openai")
    assert raw.is_closed and result.status_code == 200
    assert "content-length" not in result.headers
    assert result.headers["content-type"].startswith("text/event-stream")
    assert result.headers["x-cache"] == "bypass" and result.headers["cache-control"] == "no-store"
    packets = decode(result.text)
    assert packets[-1] == "[DONE]" and len(packets) == len(PIECES) + 3
    assert all(m["id"] == "chatcmpl-" + result.headers["x-request-id"] for m in packets[:-1])
    assert packets[0]["choices"][0]["delta"]["role"] == "assistant"
    assert content(packets) == "".join(PIECES)
    reason = "length" if length else "stop"
    assert packets[-3]["choices"][0] == {"index": 0, "delta": {}, "finish_reason": reason}
    assert packets[-2]["choices"] == []
    assert packets[-2]["usage"] == dict(prompt_tokens=12, completion_tokens=6, total_tokens=18)
    (entry,) = box.batch(1)
    assert entry.status == ("truncated" if length else "ok")
    assert entry.method == ("no_credit" if length else "observed")
    assert entry.attempts[0].usage.read == 4
    assert entry.attempts[0].usage.write == (2 if provider == "anthropic" else 0)
    expected = "0.000068" if provider == "anthropic" else "0.000066"
    assert entry.attempts[0].usd == Decimal(expected)
    assert PRIVATE not in caplog.text + result.text + entry.model_dump_json()
    assert "Private test question" not in caplog.text + result.text + entry.model_dump_json()
    assert "Café" not in caplog.text + entry.model_dump_json()
    record = next(
        json.loads(r.message)
        for r in caplog.records
        if r.name == "uvicorn.error" and r.message.startswith("{")
    )
    assert record["outcome"] == reason and record["first_text_ms"] <= record["duration_ms"]


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_no_usage_trailer_requested_but_accounted(provider, box):
    async with session(lambda _: response(transcript(provider)), box) as http:
        result = await http.post(PATH, json=body(provider, with_usage=False))
    assert all("usage" not in m for m in decode(result.text)[:-1])
    assert box.batch(1)[0].attempts[0].usage.output == 6


@pytest.mark.parametrize("provider", PROVIDERS)
async def test_missing_or_intermediate_usage_is_unknown(provider, box):
    async with session(lambda _: response(transcript(provider, usage=False)), box) as http:
        result = await http.post(PATH, json=body(provider))
    assert decode(result.text)[-2]["usage"] is None
    assert box.batch(1)[0].attempts[0].usage is None


async def test_demo_and_auth_contract(box):
    async with session(lambda _: pytest.fail("outbound dispatch"), box) as http:
        result = await http.post(PATH, json=body("demo"))
        assert (
            await http.post(PATH, json=body("demo"), headers={"Authorization": "wrong"})
        ).status_code == 401
        for options in ({"include_usage": "yes"}, {"other": True}):
            assert (
                await http.post(PATH, json=body("demo") | {"stream_options": options})
            ).status_code == 422
    assert content(decode(result.text)) == "Demo response. No LLM was called."
    assert box.batch(1)[0].status == "demo" and box.status()["ready"] == 1


@pytest.mark.parametrize("eol", [b"\n", b"\r", b"\r\n"])
async def test_sse_multiline_bom_comment_and_multibyte(eol):
    data = b"\xef\xbb\xbf" + eol.join(
        [
            b": heartbeat",
            b"event: demo",
            b"id: ignored",
            b"retry: 1",
            b"data: {",
            'data: "delta": "₹"'.encode(),
            b"data: }",
            b"",
            b"",
        ]
    )
    values = [f async for f in frames(response([data], width=1))]
    assert values == [Frame("demo", '{\n"delta": "₹"\n}')]


@pytest.mark.parametrize(
    "block", [b"data: partial", b"data: partial\n", b"event: error\n", b"a" * (MAX_EVENT + 1)]
)
async def test_partial_or_oversize_event_never_dispatched(block):
    with pytest.raises(Failure):
        async for _ in frames(response([block], width=4096)):
            pytest.fail("incomplete event")


@pytest.mark.parametrize(
    ("vendor", "parts", "status"),
    [
        ("openai", [b"data: \xff\n\n"], 502),
        ("openai", [b"data: not-json\n\n"], 502),
        ("openai", [b"data: []\n\n"], 502),
        ("openai", [END], 502),
        ("openai", [event({"choices": [{"delta": {}}, {"delta": {}}]})], 502),
        ("openai", [openai({"refusal": PRIVATE})], 422),
        ("openai", [openai({"tool_calls": [{"private": PRIVATE}]})], 502),
        ("openai", [openai({}, "content_filter")], 422),
        ("openai", [event({"error": {"type": "rate_limit_error", "message": PRIVATE}})], 429),
        ("anthropic", [claude("message_stop")], 502),
        (
            "anthropic",
            [claude("error", error={"type": "overloaded_error", "message": PRIVATE})],
            503,
        ),
        (
            "anthropic",
            [
                claude("message_start", message={}),
                claude("content_block_start", index=0, content_block={"type": "tool_use"}),
            ],
            502,
        ),
        (
            "anthropic",
            [
                claude("message_start", message={}),
                claude("message_delta", delta={"stop_reason": "refusal"}),
            ],
            422,
        ),
        ("gemini", [event({"promptFeedback": {"blockReason": "SAFETY"}})], 422),
        ("gemini", [gemini(PRIVATE, "PROHIBITED_CONTENT")], 422),
        ("gemini", [event({"candidates": [{"content": {"parts": [{"functionCall": {}}]}}]})], 502),
        ("gemini", [gemini("", "STOP")], 502),
    ],
)
async def test_failure_before_text_is_http(vendor, parts, status, box):
    upstream = response(parts)
    async with session(lambda _: upstream, box, Limits(attempts=3)) as http:
        result = await http.post(PATH, json=body(vendor))
    assert result.status_code == status and result.headers["content-type"].startswith(
        "application/json"
    )
    assert set(result.json()["error"]) == {"code"}
    assert PRIVATE not in result.text and upstream.is_closed
    (one,) = box.batch(1)
    assert one.status == "failed" and len(one.attempts) == 1


@pytest.mark.parametrize(
    ("vendor", "parts"),
    [
        ("openai", [openai({"content": "ok"}), openai({}, "stop")]),
        ("openai", [openai({"content": "ok"}), httpx.ReadTimeout(PRIVATE)]),
        ("openai", [openai({"content": "ok"}), httpx.ReadError(PRIVATE)]),
        ("openai", [openai({"content": "ok"}), event({"error": {"code": "rate_limit_exceeded"}})]),
        ("anthropic", transcript("anthropic")[:-1]),
        (
            "anthropic",
            transcript("anthropic")[:-2] + [claude("error", error={"type": "overloaded_error"})],
        ),
        ("gemini", [gemini("first"), gemini(PRIVATE, "SAFETY")]),
        ("gemini", [gemini("first")]),
    ],
)
async def test_incomplete_or_midstream_error_is_never_replayed(vendor, parts, box):
    calls = []
    upstream = response(parts)

    def handler(req):
        calls.append(req)
        return upstream

    async with session(handler, box, Limits(attempts=3)) as http:
        result = await http.post(PATH, json=body(vendor))
    messages = decode(result.text)
    assert result.status_code == 200 and content(messages)
    assert set(messages[-1]) == {"error"} and "[DONE]" not in messages
    assert all(m.get("choices", [{}])[0].get("finish_reason") is None for m in messages)
    assert PRIVATE not in result.text and len(calls) == 1 and upstream.is_closed
    (stored,) = box.batch(1)
    assert stored.status == "failed" and stored.method == "no_credit"


async def test_final_usage_before_broken_close_is_still_billed(box):
    parts = transcript("openai")[:-1]
    async with session(lambda _: response(parts), box, book=price("openai")) as http:
        r = await http.post(PATH, json=body("openai"))
    assert "[DONE]" not in r.text
    (e,) = box.batch(1)
    assert e.attempts[0].usd == Decimal("0.000066") and e.status == "failed"


async def test_unexpected_sse_content_type_and_late_model_mismatch(box):
    upstream = response(transcript("openai"))
    upstream.headers["content-type"] = "application/json"
    async with session(lambda _: upstream, box) as http:
        result = await http.post(PATH, json=body("openai"))
    assert result.status_code == 502 and upstream.is_closed
    start = event({"model": "wrong", "choices": [{"delta": {}}]})
    async with session(
        lambda _: response([start, *transcript("openai")]), box, book=price("openai")
    ) as http:
        await http.post(PATH, json=body("openai"))
    line = box.batch(2)[1].attempts[0]
    assert line.usage and line.card is None and line.usd is None


async def test_untrusted_model_text_cannot_inject_sse_events():
    text = "line\n\ndata: [DONE]\n\nsecond"
    parts = [openai({"content": text}), openai({}, "stop"), END]
    async with session(lambda _: response(parts)) as http:
        result = await http.post(PATH, json=body("openai"))
    frames_out = decode(result.text)
    assert frames_out.count("[DONE]") == 1 and content(frames_out) == text


async def test_replay_matches_checked_in_record():
    path = Path(__file__).resolve().parents[1] / "measurements/streaming.json"
    assert await run() == json.loads(path.read_text())


@pytest.mark.parametrize(
    ("provider", "parts"),
    [
        (
            "openai",
            [
                event(
                    {
                        "choices": [{"delta": {}, "finish_reason": "content_filter"}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 6},
                    }
                )
            ],
        ),
        (
            "anthropic",
            [
                claude("message_start", message={"usage": {"input_tokens": 12}}),
                claude(
                    "message_delta", delta={"stop_reason": "refusal"}, usage={"output_tokens": 6}
                ),
            ],
        ),
        (
            "gemini",
            [gemini(PRIVATE, "SAFETY", {"promptTokenCount": 12, "candidatesTokenCount": 6})],
        ),
    ],
)
async def test_refusal_with_usage_is_billable_but_not_credited(provider, parts, box):
    async with session(lambda _: response(parts), box, book=price(provider)) as http:
        result = await http.post(PATH, json=body(provider))
    assert result.status_code == 422 and PRIVATE not in result.text
    (entry,) = box.batch(1)
    assert entry.status == "failed" and entry.method == "no_credit" and entry.baseline is None
    (line,) = entry.attempts
    assert line.usd == Decimal("0.000072")


@pytest.mark.parametrize("stream", [False, True])
async def test_malformed_usage_cannot_disagree_between_client_and_ledger(stream, box):
    invalid = {
        "prompt_tokens": 12,
        "completion_tokens": 6,
        "prompt_tokens_details": {"cached_tokens": 14},
    }
    if stream:
        raw = response([*transcript("openai")[:-2], event({"choices": [], "usage": invalid}), END])
    else:
        raw = httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": invalid,
            },
        )
    async with session(lambda _: raw, box, book=price("openai")) as http:
        result = await http.post(PATH, json=body("openai", with_usage=stream) | {"stream": stream})
    assert result.status_code == 200
    reported = decode(result.text)[-2] if stream else result.json()
    assert reported["usage"] is None
    assert box.batch(1)[0].attempts[0].usage is None

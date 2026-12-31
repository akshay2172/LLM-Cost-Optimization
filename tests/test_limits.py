"""Deterministic quota and retry tests for the shared JSON and SSE exchange."""

from datetime import UTC, datetime

import httpx
import pytest

from costs.outbox import Outbox
from gateway.limits import Limiter, Limits, delay_for, retry_after
from gateway.providers import Failure
from stream_lab.fixtures import PRIVATE, RATE, decode, response, transcript
from stream_lab.replay import DEPLOYMENTS, PATH, body, session

A = DEPLOYMENTS["openai"]
B = DEPLOYMENTS["anthropic"]


def test_window_overlaps_tenants_and_deployments_and_expires_on_the_boundary():
    t = 0
    limiter = Limiter(Limits(rpm=1, concurrent=1), clock=lambda: t)
    with limiter.slot("one", A):
        with pytest.raises(Failure) as err, limiter.slot("two", A):
            pass
        assert err.value.code == "gateway_busy"
        with limiter.slot("one", B):
            pass
    # The denied slot for a second tenant did not consume an attempt.
    with limiter.slot("two", A):
        pass
    t = 55.5
    with pytest.raises(Failure) as err, limiter.slot("one", A):
        pass
    assert (err.value.code, err.value.retry_after) == ("gateway_rate_limit", "5")
    t = 60
    with pytest.raises(RuntimeError), limiter.slot("one", A):
        raise RuntimeError()
    assert not any(limiter.active.values())


@pytest.mark.parametrize(
    "setting",
    [
        {"attempts": 0},
        {"attempts": 4},
        {"attempts": True},
        {"deadline_s": float("nan")},
        {"max_backoff_s": -1},
        {"rpm": 0},
        {"concurrent": 0},
    ],
)
def test_invalid_limits(setting):
    with pytest.raises(ValueError):
        Limits(**setting)


def test_limits_from_environment(monkeypatch):
    for name, value in [
        ("RPM", "77"),
        ("CONCURRENT", "9"),
        ("DEADLINE_S", "2.5"),
        ("ATTEMPTS", "2"),
    ]:
        monkeypatch.setenv(f"GATEWAY_{name}", value)
    assert Limits.configured() == Limits(rpm=77, concurrent=9, deadline_s=2.5, attempts=2)
    monkeypatch.setenv("GATEWAY_RPM", "private")
    with pytest.raises(SystemExit, match="Invalid gateway"):
        Limits.configured()


@pytest.mark.parametrize(
    ("hint", "expected"),
    [
        ("0", 0),
        (" 7 ", 7),
        (None, None),
        ("-2", None),
        ("1.5", None),
        ("9" * 100, None),
        ("2025", 2025),
        ("0\r\nbogus", None),
        ("Tue, 01 Jan 2030 00:00:00 GMT", None),
        ("Sat, 01 Jan 2000 00:00:03 GMT", 3),
        ("Fri, 31 Dec 1999 23:59:00 GMT", 0),
        ("Sat, 01 Jan 2000 00:00:03", None),
    ],
)
def test_only_sanitized_retry_hints(hint, expected):
    assert retry_after(hint, datetime(2000, 1, 1, tzinfo=UTC)) == expected


def test_deadline_and_server_hint_must_both_fit():
    budget = Limits(attempts=3)
    assert 0.125 <= delay_for(1, 0, 10, budget) <= 0.25
    assert 0.25 <= delay_for(2, 0, 10, budget) <= 0.5
    assert delay_for(1, 4, 6, budget) == 4
    assert delay_for(1, 6, 20, budget) is None
    assert delay_for(1, 4, 4, budget) is None
    assert delay_for(3, 0, 4, budget) is None
    assert delay_for(1, None, 4, budget) is None
    assert delay_for(1, 0, 4, Limits()) is None


def rejection(code=429, payload=RATE, hint="0"):
    return httpx.Response(code, json=payload, headers={"Retry-After": hint} if hint else {})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "payload", "hint", "expected"),
    [
        (429, RATE, None, 429),
        (429, RATE, "bad", 429),
        (429, RATE, "30", 429),
        (429, {"error": {"type": "rate_limit_error", "code": "insufficient_quota"}}, "0", 429),
        (429, {"error": {"code": "unknown"}}, "0", 429),
        (429, {}, "0", 429),
        (429, RATE | {"usage": {}}, "0", 429),
        (401, RATE, "0", 502),
        (403, RATE, "0", 502),
        (413, RATE, "0", 400),
        (500, RATE, "0", 502),
        (503, RATE, "2", 503),
        (529, RATE, "1", 503),
    ],
)
async def test_ambiguous_overlong_auth_and_failed_http_are_never_retried(
    status, payload, hint, expected
):
    calls = []

    def handler(req):
        calls.append(req)
        return rejection(status, payload, hint)

    async with session(handler, limits=Limits(attempts=3)) as http:
        result = await http.post(PATH, json=body("openai"))
    assert result.status_code == expected and len(calls) == 1 and PRIVATE not in result.text
    assert result.headers.get("Retry-After") == (
        hint if expected in (429, 503) and hint and hint.isdigit() else None
    )


@pytest.mark.anyio
@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
async def test_ambiguous_transport_failure_is_not_retried(error):
    calls = []

    def handler(req):
        calls.append(req)
        raise error(PRIVATE)

    async with session(handler, limits=Limits(attempts=3)) as http:
        result = await http.post(PATH, json=body("openai"))
    assert result.status_code in (504, 502) and len(calls) == 1 and PRIVATE not in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [True, False])
async def test_three_attempts_one_request_with_separate_ledger_lines(stream, tmp_path):
    box = Outbox(tmp_path / "cost.db", create=True)
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) < 3:
            return rejection()
        if stream:
            return response(transcript("openai"))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6},
            },
        )

    async with session(handler, box, Limits(attempts=3)) as http:
        req = body("openai", with_usage=False) | {"stream": stream}
        result = await http.post(PATH, json=req)
    assert len(calls) == 3 and len({c.content for c in calls}) == 1
    assert result.status_code == 200
    if stream:
        assert decode(result.text).count("[DONE]") == 1
    else:
        assert result.json()["choices"][0]["message"]["content"] == "ok"
    (e,) = box.batch(5)
    assert e.status == "ok" and e.method == "estimated"
    assert [line.outcome for line in e.attempts] == ["rejected", "rejected", "ok"]
    assert [line.usage is None for line in e.attempts] == [True, True, False]
    assert e.baseline == e.attempts[-1] and e.routed_full is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "reason"),
    [
        ("anthropic", {"type": "rate_limit_error"}),
        ("gemini", {"status": "RESOURCE_EXHAUSTED"}),
    ],
)
async def test_explicit_pre_stream_hints(provider, reason):
    script = iter([rejection(payload={"error": reason}), response(transcript(provider))])
    async with session(lambda _: next(script), limits=Limits(attempts=2)) as http:
        result = await http.post(PATH, json=body(provider))
    assert decode(result.text)[-1] == "[DONE]"


@pytest.mark.anyio
@pytest.mark.parametrize("attempts", [1, 2])
async def test_retry_disabled_by_default_or_blocked_by_local_quota(tmp_path, attempts):
    box = Outbox(tmp_path / "cost.db", create=True)
    calls = []

    def handler(req):
        calls.append(req)
        return rejection()

    limits = Limits(rpm=1, attempts=attempts)
    async with session(handler, box, limits) as http:
        result = await http.post(PATH, json=body("openai"))
        blocked = await http.post(PATH, json=body("openai"))
    assert result.status_code == blocked.status_code == 429
    expected = "gateway_rate_limit" if attempts == 2 else "provider_rate_limit"
    assert result.json()["error"]["code"] == expected
    assert 1 <= int(blocked.headers["Retry-After"]) <= 60
    assert len(calls) == 1 and box.status() == {"ready": 1, "pending": 0}
    (only,) = box.batch(2)
    assert len(only.attempts) == 1 and only.status == "failed" and only.method == "no_credit"

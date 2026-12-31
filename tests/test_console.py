import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway.api import create_app
from gateway.contracts import Principal
from gateway.providers import DEMO, Deployment

CHAT = "/v1/chat/completions"
BODY = {"model": "demo", "messages": [{"role": "user", "content": "secret-question"}]}
ADMIN = "a" * 40
PERSON = Principal(tenant="one", app="api", subject="user", authz_epoch=1)


def auth(token):
    return {"Authorization": "Bearer " + token}


def client(handler=None):
    keys = {ADMIN: PERSON}
    for c, update in zip(
        "bcde",
        [{"app": "different"}, {"subject": "different"}, {"tenant": "two"}, {"authz_epoch": 2}],
        strict=True,
    ):
        keys[c * 40] = PERSON.model_copy(update=update)
    deployments = {
        "demo": DEMO,
        "openrouter": Deployment("openrouter", "org/model:free", "provider-secret"),
    }
    return TestClient(
        create_app(
            keys, deployments, httpx.MockTransport(handler) if handler else None, admin_key=ADMIN
        ),
        headers=auth(ADMIN),
    )


def test_scoped_history_no_text_or_secrets():
    with client() as c:
        assert c.get("/console/session", headers=auth("invalid")).status_code == 401
        session = c.get("/console/session")
        assert session.json()["admin"]
        assert "provider-secret" not in session.text and ADMIN not in session.text
        r = c.post(CHAT, json=BODY)
        history = c.get("/console/requests")
        assert history.json()[0]["request_id"] == r.headers["X-Request-ID"]
        assert history.json()[0]["usd"] is None
        assert "secret-question" not in history.text and "Demo response" not in history.text
        for char in "bcde":
            headers = auth(char * 40)
            assert c.get("/console/requests", headers=headers).json() == []
            for path in ["ledger", "keys"]:
                assert c.get("/console/" + path, headers=headers).status_code == 403
            assert c.post("/console/fixtures?action=seed", headers=headers).status_code == 403


def test_scoped_keys_and_revocation():
    with client() as c:
        result = c.post("/console/keys", json={"alias": "demo", "minutes": 15}).json()
        h = auth(result["token"])
        assert result["token"] not in c.get("/console/keys").text
        assert c.get("/console/requests", headers=h).status_code == 403
        assert c.post(CHAT, json=BODY | {"model": "openrouter"}, headers=h).status_code == 403
        assert c.post(CHAT, json=BODY, headers=h).status_code == 200
        assert c.delete("/console/keys/" + result["id"]).is_success
        assert c.post(CHAT, json=BODY, headers=h).status_code == 401


def test_replay_is_offline_and_respects_cutoff():
    with client() as c:
        counts = []
        for score in [0.7, 1]:
            result = c.get("/console/replay", params={"threshold": score}).json()
            assert "reference_full" in result["arms"]
            counts.append(result["cosine"]["accepted"])
        assert counts[0] > counts[1]
        assert c.get("/console/requests").json() == []


@pytest.mark.parametrize("mode", ["stop", "length", "error", "interrupted"])
def test_openrouter_stream(mode):
    def respond(req):
        assert str(req.url) == "https://openrouter.ai/api/v1/chat/completions"
        assert req.headers["Authorization"] == "Bearer provider-secret"
        assert json.loads(req.content)["stream_options"]["include_usage"]
        items = [{"choices": [{"delta": {"content": "answer"}}]}]
        if mode == "error":
            items.append({"choices": [{"error": {"code": 429, "message": "private"}}]})
        elif mode != "interrupted":
            items.extend(
                [
                    {"choices": [{"delta": {}, "finish_reason": mode}]},
                    {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
                ]
            )
            if mode == "stop":
                items[-1]["choices"] = [
                    {
                        "index": 0,
                        "delta": {"content": "", "role": "assistant"},
                        "finish_reason": mode,
                    }
                ]
        wire = ": keepalive\n\n" + "".join("data: " + json.dumps(item) + "\n\n" for item in items)
        if mode != "interrupted":
            wire += "data: [DONE]\n\n"
        return httpx.Response(200, text=wire, headers={"Content-Type": "text/event-stream"})

    with client(respond) as c:
        r = c.post(
            CHAT,
            json=BODY
            | {"model": "openrouter", "stream": True, "stream_options": {"include_usage": True}},
        )
        row = c.get("/console/requests").json()[0]
        assert "answer" in r.text and "private" not in r.text
        if mode in ("stop", "length"):
            assert row["outcome"] == mode and row["usage"]["total_tokens"] == 5
            assert "[DONE]" in r.text
        else:
            assert "[DONE]" not in r.text and row["outcome"] in (
                "provider_rate_limit",
                "stream_incomplete",
            )


@pytest.mark.skipif(not os.getenv("REDIS_URL"), reason="Redis Search required")
def test_fixture_controls():
    with client() as c:
        path = "/console/fixtures?action="
        rows = c.post(path + "seed").json()
        assert len(rows) == 2
        assert len(c.post(path + "quarantine&entry=" + rows[0]["id"]).json()) == 1
        assert c.post(path + "invalidate").json() == []
        assert c.post(path + "inspect").json() == []
        assert c.post(CHAT, json=BODY).headers["X-Cache"] == "bypass"

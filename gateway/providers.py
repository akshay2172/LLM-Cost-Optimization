"""Explicit dispatch only. Each alias points to one server-configured deployment."""

import os
import re
from dataclasses import dataclass, field

import httpx

from costs.capture import usage
from costs.ledger import Tokens

from .contracts import Chat, Reply


class Failure(Exception):
    def __init__(self, status: int, code: str, retry_after: str | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class Deployment:
    provider: str
    model: str
    key: str = field(default="", repr=False)


DEMO = Deployment("demo", "demo-v1")


def from_environment() -> dict[str, Deployment]:
    result = {"demo": DEMO}
    for name in ("openai", "anthropic", "gemini", "openrouter"):
        model = os.getenv(f"GATEWAY_{name.upper()}_MODEL")
        if not model:
            continue
        key = os.getenv(f"{name.upper()}_API_KEY")
        if not key or not re.fullmatch(r"[a-zA-Z0-9._:/-]+", model):
            raise RuntimeError(f"Check model ID and API key for {name}")
        result[name] = Deployment(name, model, key)
    return result


def _wire(d: Deployment, chat: Chat):
    messages = [m.model_dump() for m in chat.messages]
    if d.provider == "openrouter":
        body = {
            "model": d.model,
            "messages": messages,
            "max_tokens": chat.max_tokens,
        }
        if chat.temperature is not None:
            body["temperature"] = chat.temperature
        return (
            "https://openrouter.ai/api/v1/chat/completions",
            {"Authorization": f"Bearer {d.key}"},
            body,
        )
    if d.provider == "openai":
        body = {
            "model": d.model,
            "messages": messages,
            "max_completion_tokens": chat.max_tokens,
        }
        if chat.temperature is not None:
            body["temperature"] = chat.temperature
        return (
            "https://api.openai.com/v1/chat/completions",
            {"Authorization": f"Bearer {d.key}"},
            body,
        )

    # Keep the supported contract small. Never silently drop a setting.
    if chat.temperature is not None:
        raise Failure(400, "temperature_unsupported_for_deployment")
    system = messages.pop(0)["content"] if messages[0]["role"] == "system" else None
    if d.provider == "anthropic":
        body = {"model": d.model, "messages": messages, "max_tokens": chat.max_tokens}
        if system is not None:
            body["system"] = system
        return (
            "https://api.anthropic.com/v1/messages",
            {"x-api-key": d.key, "anthropic-version": "2023-06-01"},
            body,
        )
    if d.provider == "gemini":
        body = {
            "contents": [
                {
                    "role": "model" if m["role"] == "assistant" else "user",
                    "parts": [{"text": m["content"]}],
                }
                for m in messages
            ],
            "generationConfig": {"maxOutputTokens": chat.max_tokens},
        }
        if system is not None:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        return (
            f"https://generativelanguage.googleapis.com/v1beta/models/{d.model}:generateContent",
            {"x-goog-api-key": d.key},
            body,
        )
    raise Failure(400, "unknown_provider")


def counts(tokens: Tokens | None):
    if tokens is None:
        return None
    return {
        "prompt_tokens": tokens.input,
        "completion_tokens": tokens.output,
        "total_tokens": tokens.input + tokens.output,
    }


GEMINI_BLOCKED = (
    "SAFETY",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "RECITATION",
    "SPII",
    "IMAGE_SAFETY",
    "IMAGE_PROHIBITED_CONTENT",
)


def gemini_text(parts):
    if not isinstance(parts, list):
        raise ValueError("Invalid parts")
    texts = []
    for part in parts:
        if not isinstance(part, dict) or set(part) - {"text", "thought", "thoughtSignature"}:
            raise Failure(502, "unsupported_stream_content")
        if type(part.get("thought", False)) is not bool:
            raise ValueError("Malformed thought flag")
        if not part.get("thought"):
            if "text" not in part and "thoughtSignature" not in part:
                raise ValueError("Empty part")
            texts.append(part.get("text", ""))
    return "".join(texts)


def _parse(provider: str, data: dict) -> Reply:
    if provider in ("openai", "openrouter"):
        if len(data["choices"]) != 1:
            raise ValueError("Expected a single choice")
        choice = data["choices"][0]
        if choice["message"].get("refusal") or choice["finish_reason"] == "content_filter":
            raise Failure(422, "upstream_declined")
        if any(choice["message"].get(k) for k in ("tool_calls", "function_call", "audio")):
            raise ValueError("Unsupported content")
        text = choice["message"]["content"]
        finish = {"stop": "stop", "length": "length"}[choice["finish_reason"]]
    elif provider == "anthropic":
        reason = data["stop_reason"]
        if reason == "refusal":
            raise Failure(422, "upstream_declined")
        finish = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length"}[reason]
        if any(p["type"] not in ("text", "thinking", "redacted_thinking") for p in data["content"]):
            raise ValueError("Unsupported content")
        text = "".join(p["text"] for p in data["content"] if p["type"] == "text")
    else:
        if data.get("promptFeedback", {}).get("blockReason"):
            raise Failure(422, "upstream_declined")
        if len(data["candidates"]) != 1:
            raise ValueError("Expected a single candidate")
        choice = data["candidates"][0]
        if choice["finishReason"] in GEMINI_BLOCKED:
            raise Failure(422, "upstream_declined")
        finish = {"STOP": "stop", "MAX_TOKENS": "length"}[choice["finishReason"]]
        text = gemini_text(choice["content"]["parts"])
    if not isinstance(text, str) or not text.strip():
        raise ValueError("No usable text")
    text.encode("utf-8")
    return Reply(text, finish, counts(usage(provider, data)))


def wire(deployment: Deployment, chat: Chat):
    url, headers, body = _wire(deployment, chat)
    if chat.stream:
        headers["Accept"] = "text/event-stream"
        if deployment.provider == "gemini":
            url = url.removesuffix(":generateContent") + ":streamGenerateContent?alt=sse"
        else:
            body["stream"] = True
            if deployment.provider in ("openai", "openrouter"):
                body["stream_options"] = {"include_usage": True}
    return url, headers, body


async def complete(
    client: httpx.AsyncClient, deployment: Deployment, chat: Chat, meter=None
) -> Reply:
    """Compatibility entry point for the previous single JSON call."""
    from .exchange import exchange
    from .limits import Limiter, Limits

    if chat.stream:
        raise Failure(400, "stream_sink_required")
    return await exchange(client, deployment, chat, Limiter(Limits()), "internal", meter)

"""Text-only, single-choice state machines. Provider payloads never reach the client."""

import json
from collections.abc import Awaitable, Callable

import httpx

from costs.capture import usage

from .contracts import Reply
from .providers import GEMINI_BLOCKED, Failure, counts, gemini_text
from .sse import Frame, frames

Emit = Callable[[str], Awaitable[None]]


def require(condition):
    if not condition:
        raise Failure(502, "invalid_upstream_stream")


def stream_error(blob):
    error = blob.get("error", {})
    if not isinstance(error, dict):
        raise Failure(502, "upstream_stream_error")
    label = error.get("type") or error.get("status") or error.get("code")
    if label in ("rate_limit_error", "rate_limit_exceeded", "RESOURCE_EXHAUSTED", 429):
        raise Failure(429, "provider_rate_limit")
    if label in ("overloaded_error", "UNAVAILABLE", 503, 529):
        raise Failure(503, "provider_unavailable")
    if label in ("safety", "content_filter", "refusal"):
        raise Failure(422, "upstream_declined")
    raise Failure(502, "upstream_stream_error")


class Decoder:
    def __init__(self, provider, meter=None):
        self.provider = provider
        self.meter = meter
        self.finish = None
        self.done = False
        self.tokens = None
        self.has_text = False

    def record_usage(self, body):
        self.tokens = usage(self.provider, body)
        if self.meter:
            self.meter.tokens = self.tokens

    def inspect_model(self, body):
        if self.meter:
            self.meter.check_model(body)

    def end(self, reason, mapping):
        require(self.finish is None and reason in mapping)
        self.finish = mapping[reason]

    def parse(self, frame: Frame):
        if frame.data.strip() == "[DONE]" and self.provider in ("openai", "openrouter"):
            require(self.finish is not None and frame.event != "error")
            self.done = True
            return ""
        blob = json.loads(frame.data)
        require(isinstance(blob, dict))
        self.inspect_model(blob)
        if frame.event == "error" or "error" in blob or blob.get("type") == "error":
            if "usage" in blob or "usageMetadata" in blob:
                self.record_usage(blob)
            stream_error(blob)
        text = self.consume(frame.event, blob)
        require(isinstance(text, str))
        if text:
            text.encode("utf-8")  # Reject unpaired JSON surrogates before sending headers.
            self.has_text |= bool(text.strip())
        return text

    def consume(self, event, blob):
        raise NotImplementedError

    def result(self):
        if not (self.finish and self.done):
            raise Failure(502, "stream_incomplete")
        require(self.has_text)
        return Reply("", self.finish, counts(self.tokens))


class OpenAI(Decoder):
    seen_usage = False

    def consume(self, event, blob):
        choices = blob["choices"]
        require(isinstance(choices, list))
        # A separate usage-only trailer may follow the finish chunk.
        if not choices:
            require(self.finish is not None and "usage" in blob and not self.seen_usage)
            self.record_usage(blob)
            self.seen_usage = True
            return ""
        require(len(choices) == 1)
        item = choices[0]
        if item.get("error") is not None:
            stream_error(item)
        require(item.get("index", 0) == 0)
        delta = item.get("delta", {})
        require(isinstance(delta, dict) and delta.get("role", "assistant") == "assistant")
        if self.finish is not None:
            # OpenRouter may repeat the final reason on a content-free billing trailer.
            require(
                self.provider == "openrouter"
                and not self.seen_usage
                and item.get("finish_reason") == self.finish
                and isinstance(blob.get("usage"), dict)
                and delta.get("content") in ("", None)
                and not any(value for key, value in delta.items() if key != "role")
            )
            self.record_usage(blob)
            self.seen_usage = True
            return ""
        if item.get("finish_reason") is not None and blob.get("usage") is not None:
            self.record_usage(blob)
        if delta.get("refusal") or item.get("finish_reason") == "content_filter":
            raise Failure(422, "upstream_declined")
        if any(delta.get(k) for k in ("tool_calls", "function_call", "audio")):
            raise Failure(502, "unsupported_stream_content")
        if (reason := item.get("finish_reason")) is not None:
            self.end(reason, {"stop": "stop", "length": "length"})
        text = delta.get("content")
        return "" if text is None else text


class Anthropic(Decoder):
    def __init__(self, provider, meter):
        super().__init__(provider, meter)
        self.started = False
        self.block = None
        self.index = 0
        self.totals = {}

    def consume(self, event, blob):
        kind = blob["type"]
        require(event in ("", "message", kind))
        if kind == "ping":
            return ""
        if kind == "message_start":
            require(not self.started)
            self.started = True
            message = blob["message"]
            self.inspect_model(message)
            require(message.get("role", "assistant") == "assistant" and not message.get("content"))
            initial = message.get("usage")
            if isinstance(initial, dict):
                for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                    if k in initial:
                        self.totals[k] = initial[k]
            return ""
        require(self.started)
        if kind == "message_stop":
            require(self.block is None and self.finish is not None)
            self.done = True
            return ""
        if kind == "message_delta":
            require(self.block is None)
            delta = blob["delta"]
            reason = delta.get("stop_reason")
            raw = blob.get("usage")
            if isinstance(raw, dict):
                # These are running totals. Ignore unfinished estimates when a stream breaks.
                for k in (
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                    "output_tokens",
                ):
                    if k in raw:
                        self.totals[k] = raw[k]
            if (
                (self.finish or reason is not None)
                and isinstance(raw, dict)
                and "output_tokens" in raw
            ):
                self.record_usage({"usage": self.totals})
            if reason == "refusal":
                raise Failure(422, "upstream_declined")
            if reason is not None:
                self.end(
                    reason, {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length"}
                )
            return ""
        require(self.finish is None and blob["index"] == self.index)
        if kind == "content_block_start":
            require(self.block is None)
            block = blob["content_block"]
            self.block = block["type"]
            if self.block == "text":
                return block.get("text", "")
            if self.block not in ("thinking", "redacted_thinking"):
                raise Failure(502, "unsupported_stream_content")
        elif kind == "content_block_stop":
            require(self.block is not None)
            self.block = None
            self.index += 1
        elif kind == "content_block_delta":
            require(self.block is not None)
            delta = blob["delta"]
            if self.block == "text":
                require(delta["type"] == "text_delta")
                return delta["text"]
            require(delta["type"] in ("thinking_delta", "signature_delta"))
        else:
            raise Failure(502, "unsupported_stream_content")
        return ""


class Gemini(Decoder):
    def consume(self, event, blob):
        if blob.get("promptFeedback", {}).get("blockReason"):
            self.record_usage(blob)
            raise Failure(422, "upstream_declined")
        choices = blob.get("candidates", [])
        require(isinstance(choices, list))
        if not choices:
            require("usageMetadata" in blob or "promptFeedback" in blob)
            if self.finish and "usageMetadata" in blob:
                self.record_usage(blob)
            return ""
        require(len(choices) == 1 and not self.finish)
        item = choices[0]
        require(item.get("index", 0) == 0)
        reason = item.get("finishReason")
        if reason not in (None, "FINISH_REASON_UNSPECIFIED"):
            self.record_usage(blob)
            if reason in GEMINI_BLOCKED:
                raise Failure(422, "upstream_declined")
            self.end(reason, {"STOP": "stop", "MAX_TOKENS": "length"})
        parts = item.get("content", {}).get("parts", [])
        return gemini_text(parts)

    def result(self):
        # Gemini uses a finish reason and clean HTTP EOF, without OpenAI's sentinel.
        self.done = True
        return super().result()


async def consume(provider: str, response: httpx.Response, emit: Emit, meter=None) -> Reply:
    decoder = {"openai": OpenAI, "openrouter": OpenAI, "anthropic": Anthropic, "gemini": Gemini}[
        provider
    ](provider, meter)
    try:
        async for frame in frames(response):
            text = decoder.parse(frame)
            if text:
                await emit(text)
            if decoder.done:
                break
        return decoder.result()
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        raise Failure(502, "invalid_upstream_stream") from None

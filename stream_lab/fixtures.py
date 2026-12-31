"""Handwritten text-only examples. All provider responses and counts here are synthetic."""

import json

import httpx

END = b"data: [DONE]\n\n"
TYPED = {"content-type": "text/event-stream; charset=utf-8"}
PIECES = ("Café", " costs ", "₹40.")
PRIVATE = "hidden fixture data"
RATE = {"error": {"code": "rate_limit_exceeded", "message": PRIVATE}}


def event(data, kind=None):
    header = f"event: {kind}\n" if kind else ""
    return (header + "data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode()


def openai(delta, finish=None):
    return event(
        {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], "usage": None}
    )


def claude(kind, **params):
    return event({"type": kind, **params}, kind)


def gemini(text, reason=None, usage=None):
    candidate = {"index": 0, "content": {"role": "model", "parts": [{"text": text}]}}
    if reason:
        candidate["finishReason"] = reason
    return event({"candidates": [candidate], "usageMetadata": usage or {"promptTokenCount": 12}})


def transcript(provider, *, length=False, usage=True):
    """Each successful transcript describes 12 input and 6 output tokens."""
    if provider == "openai":
        parts = [
            openai({"role": "assistant", "content": ""}),
            *(openai({"content": s}) for s in PIECES),
            openai({}, "length" if length else "stop"),
        ]
        if usage:
            parts.append(
                event(
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 12,
                            "completion_tokens": 6,
                            "prompt_tokens_details": {"cached_tokens": 4},
                            "completion_tokens_details": {"reasoning_tokens": 2},
                        },
                    }
                )
            )
        return [*parts, END]
    if provider == "anthropic":
        initial = {
            "input_tokens": 6,
            "cache_read_input_tokens": 4,
            "cache_creation_input_tokens": 2,
            "output_tokens": 1,
        }
        return [
            claude("message_start", message={"content": [], "role": "assistant", "usage": initial}),
            claude("ping"),
            claude(
                "content_block_start", index=0, content_block={"type": "thinking", "thinking": ""}
            ),
            claude(
                "content_block_delta",
                index=0,
                delta={"type": "thinking_delta", "thinking": PRIVATE},
            ),
            claude("content_block_stop", index=0),
            claude("content_block_start", index=1, content_block={"type": "text", "text": ""}),
            *(
                claude("content_block_delta", index=1, delta={"type": "text_delta", "text": s})
                for s in PIECES
            ),
            claude("content_block_stop", index=1),
            claude("message_delta", delta={"stop_reason": None}, usage={"output_tokens": 2}),
            claude(
                "message_delta",
                delta={"stop_reason": "max_tokens" if length else "end_turn"},
                usage={"output_tokens": 6} if usage else {},
            ),
            claude("message_stop"),
        ]
    if provider == "gemini":
        totals = {
            "promptTokenCount": 12,
            "cachedContentTokenCount": 4,
            "candidatesTokenCount": 4,
            "thoughtsTokenCount": 2,
        }
        return [
            event({"candidates": [{"content": {"parts": [{"text": PRIVATE, "thought": True}]}}]}),
            *(gemini(s) for s in PIECES[:-1]),
            gemini(PIECES[-1], "MAX_TOKENS" if length else "STOP", totals if usage else None),
        ]
    raise ValueError("Unknown fixture")


class Fragmented(httpx.AsyncByteStream):
    def __init__(self, parts, *, width=7):
        self.parts = parts
        self.width = width
        self.closed = False

    async def __aiter__(self):
        for block in self.parts:
            if isinstance(block, Exception):
                raise block
            for i in range(0, len(block), self.width):
                yield block[i : i + self.width]

    async def aclose(self):
        self.closed = True


def response(parts, *, width=7):
    return httpx.Response(200, headers=TYPED, stream=Fragmented(parts, width=width))


def decode(data):
    """Parse our own downstream format, which always uses one data line per event."""
    messages = []
    for line in data.splitlines():
        if line:
            assert line.startswith("data: ")
            value = line[6:]
            messages.append(value if value == "[DONE]" else json.loads(value))
    return messages


def content(messages):
    return "".join(
        choice["delta"].get("content", "")
        for m in messages
        if isinstance(m, dict)
        for choice in m.get("choices", [])
    )

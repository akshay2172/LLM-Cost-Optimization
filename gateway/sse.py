"""SSE framing on byte streams. No buffering of a complete assistant answer."""

from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

from .providers import Failure

MAX_EVENT = 256 * 1024
MAX_BODY = 8 * 1024 * 1024


@dataclass(frozen=True)
class Frame:
    event: str
    data: str


async def frames(response: httpx.Response) -> AsyncIterator[Frame]:
    """Split at CR, LF or CRLF before decoding, even when UTF-8 spans TCP reads."""
    if (
        response.headers.get("content-type", "").split(";")[0].strip().lower()
        != "text/event-stream"
    ):
        raise Failure(502, "invalid_stream_type")
    line = bytearray()
    data = []
    name = ""
    pending_cr = False
    first = True
    size = total = 0
    async for block in response.aiter_bytes():
        total += len(block)
        if total > MAX_BODY:
            raise Failure(502, "upstream_response_too_large")
        for byte in block:
            if pending_cr:
                pending_cr = False
                if byte == 10:
                    continue
            size += 1
            if size > MAX_EVENT:
                raise Failure(502, "upstream_event_too_large")
            if byte not in (10, 13):
                line.append(byte)
                continue
            pending_cr = byte == 13
            text = line.decode("utf-8-sig" if first else "utf-8", errors="strict")
            first = False
            line.clear()
            if not text:
                if data:
                    yield Frame(name, "\n".join(data))
                name = ""
                data = []
                size = 0
                continue
            field, _, value = text.partition(":")
            value = value.removeprefix(" ")
            if field == "data":
                data.append(value)
            elif field == "event":
                name = value
            # Heartbeat comments, retry, id and extensions are not forwarded.
    if data or line or name:
        raise Failure(502, "stream_incomplete")

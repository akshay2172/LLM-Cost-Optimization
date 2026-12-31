"""Plain ASGI so logging runs at the end of a stream, not at response headers."""

import json
import logging
import time
from uuid import uuid4

from starlette.datastructures import MutableHeaders

log = logging.getLogger("uvicorn.error")


class Metadata:
    def __init__(self, app, console=None):
        self.console = console
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        state = scope.setdefault("state", {})
        state.update(request_id=uuid4().hex, started=time.monotonic())
        chat = scope["path"] == "/v1/chat/completions"
        status = None

        async def outgoing(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = state["request_id"]
                headers["Cache-Control"] = "no-store"
                if chat:
                    headers["X-Cache"] = state.get("cache", "bypass")
                    if state.get("reviewable"):
                        headers["X-Review"] = "eligible"
                    headers["X-Route"] = state.get("route", "explicit")
            await send(message)

        try:
            await self.app(scope, receive, outgoing)
        finally:
            if chat:
                record = {
                    key: state.get(key)
                    for key in (
                        "request_id",
                        "provider",
                        "usage",
                        "stream",
                        "attempts",
                        "first_text_ms",
                        "outcome",
                    )
                }
                record.update(
                    status=status,
                    cache=state.get("cache", "bypass"),
                    route=state.get("route", "explicit"),
                    duration_ms=round(1000 * (time.monotonic() - state["started"]), 2),
                )
                log.info(json.dumps(record))
                if self.console and "principal" in state:
                    self.console.record(state, record)

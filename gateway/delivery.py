"""SSE response lifetime, including cancellation while the upstream is still idle."""

import asyncio
import json
import time

from fastapi.responses import JSONResponse, Response

from .optimization import dispatch
from .providers import Failure


def json_error(exc):
    headers = {"Retry-After": exc.retry_after} if exc.retry_after else {}
    if exc.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse({"error": {"code": exc.code}}, status_code=exc.status, headers=headers)


def packet(body):
    return (
        b"data: " + json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode() + b"\n\n"
    )


async def disconnect(receive):
    while True:
        if (await receive())["type"] == "http.disconnect":
            return


class ChatEvents(Response):
    media_type = "text/event-stream"

    def __init__(self, request, payload, deployment, tenant, meter):
        super().__init__(headers={"X-Accel-Buffering": "no"})
        del self.headers["content-length"]
        self.request, self.payload, self.deployment = request, payload, deployment
        self.tenant, self.meter = tenant, meter
        self.meta = {
            "object": "chat.completion.chunk",
            "id": "chatcmpl-" + request.state.request_id,
            "created": int(time.time()),
            "model": deployment.model,
        }
        self.started = False
        self.finish = None

    def chunk(self, delta, reason=None):
        return packet(
            self.meta | {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        )

    async def deliver(self, scope, receive, send):
        state = self.request.state

        async def write(buf, last=False):
            await send({"type": "http.response.body", "body": buf, "more_body": not last})

        async def emit(text):
            first = not self.started
            if first:
                self.meta["model"] = state.model
                await send(
                    {"type": "http.response.start", "status": 200, "headers": self.raw_headers}
                )
                self.started = True
            delta = {"content": text}
            if first:
                delta["role"] = "assistant"
            await write(self.chunk(delta))
            if first:
                state.first_text_ms = round(1000 * (time.monotonic() - state.started), 2)

        try:
            app = self.request.app.state
            reply = await dispatch(
                app.client,
                self.deployment,
                self.payload,
                app.limiter,
                self.tenant,
                self.meter,
                emit,
                state,
            )
            state.usage = reply.usage
            # Buffer only the terminal metadata. Missing usage stays null.
            trailer = self.chunk({}, reply.finish)
            if self.payload.stream_options and self.payload.stream_options.include_usage:
                trailer += packet(self.meta | {"choices": [], "usage": reply.usage})
            async with asyncio.timeout(5):
                await write(trailer + b"data: [DONE]\n\n", last=True)
            self.finish = reply.finish
            state.outcome = reply.finish
        except Failure as exc:
            state.outcome = exc.code
            if not self.started:
                await json_error(exc)(scope, receive, send)
            else:
                # HTTP status is already committed. A partial answer never gets [DONE].
                async with asyncio.timeout(5):
                    await write(packet({"error": {"code": exc.code}}), last=True)

    async def __call__(self, scope, receive, send):
        # The FastAPI request body is already consumed. Only this task watches receive.
        runner = asyncio.create_task(self.deliver(scope, receive, send))
        watcher = asyncio.create_task(disconnect(receive))
        self.request.state.outcome = "disconnected"
        try:
            done, _ = await asyncio.wait({runner, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if runner in done:
                await runner
        except (OSError, TimeoutError):
            self.request.state.outcome = "disconnected"
        finally:
            for task in (runner, watcher):
                if not task.done():
                    task.cancel()
            await asyncio.gather(runner, watcher, return_exceptions=True)
            if self.meter:
                await asyncio.shield(self.meter.finish(self.finish))

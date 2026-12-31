"""The chat path remains independent of the optional console sandbox."""

import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles

from costs.capture import Accounting, Meter

from .console import Console
from .contracts import GatewayChat, Principal
from .delivery import ChatEvents, json_error
from .limits import Limiter, Limits
from .metadata import Metadata
from .optimization import Optimizer, Options, dispatch
from .providers import Deployment, Failure

bearer = HTTPBearer(auto_error=False)


def create_app(
    keys: dict[str, Principal],
    deployments: dict[str, Deployment],
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    optimization: Options | None = None,
    admin_key: str | None = None,
    accounting: Accounting | None = None,
    limits: Limits | None = None,
) -> FastAPI:
    if not keys or any(len(k) < 32 or not k.isascii() or any(c.isspace() for c in k) for k in keys):
        raise ValueError("Use random ASCII bearer tokens of at least 32 characters without spaces.")
    if accounting:
        for label in [s for v in keys.values() for s in (v.tenant, v.app)] + [
            s for d in deployments.values() for s in (d.provider, d.model)
        ]:
            if not label.strip() or "\x00" in label or len(label) > 256:
                raise ValueError("Invalid accounting identifier in gateway configuration")
    optimizer = None
    if optimization:
        if "auto" in deployments:
            raise ValueError("auto is reserved for automatic selection")
        reference = deployments[optimization.reference]
        optimizer = Optimizer(optimization, reference)
        deployments = {"auto": reference, **deployments}
    console = Console(keys, deployments, admin_key, accounting)

    async def authenticate(
        request: Request,
        creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ):
        return console.authenticate(request, creds.credentials if creds else "")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30, connect=5),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            app.state.client = client
            app.state.limiter = Limiter(limits or Limits())
            async with console.resources:
                if optimizer and optimizer.db:
                    console.resources.push_async_callback(optimizer.db.aclose)
                yield

    app = FastAPI(title="LLM Gateway", lifespan=lifespan)

    app.state.optimizer = optimizer
    app.add_middleware(Metadata, console=console)
    console.register(app, authenticate)

    @app.exception_handler(Failure)
    async def fail(request: Request, exc: Failure):
        request.state.outcome = exc.code
        return json_error(exc)

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, exc: RequestValidationError):
        # Framework validation errors can contain entire messages.
        return JSONResponse({"error": {"code": "invalid_chat_request"}}, status_code=422)

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.post(
        "/v1/chat/completions",
        responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
    )
    async def chat(
        request: Request,
        payload: GatewayChat,
        principal: Annotated[Principal, Depends(authenticate)],
    ):
        request.state.stream = payload.stream
        deployment = deployments.get(payload.model)
        if deployment is None:
            raise Failure(400, "unknown_model_alias")
        if request.state.allowed_alias and payload.model != request.state.allowed_alias:
            raise Failure(403, "model_not_allowed")
        request.state.optimizer = optimizer if payload.model == "auto" else None
        request.state.alias = payload.model
        request.state.model = deployment.model
        request.state.provider = deployment.provider
        meter = (
            Meter(accounting, request.state.request_id, principal, deployment)
            if accounting
            else None
        )
        request.state.meter = meter
        if payload.stream:
            return ChatEvents(request, payload, deployment, principal.tenant, meter)
        finish = None
        try:
            reply = await dispatch(
                request.app.state.client,
                deployment,
                payload,
                request.app.state.limiter,
                principal.tenant,
                meter,
                state=request.state,
            )
            finish = reply.finish
            request.state.outcome = finish
        finally:
            if meter:
                await meter.finish(finish)
        request.state.usage = reply.usage
        return {
            "id": "chatcmpl-" + request.state.request_id,
            "created": int(time.time()),
            "object": "chat.completion",
            "model": request.state.model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": reply.finish,
                    "message": {"role": "assistant", "content": reply.text},
                }
            ],
            "usage": reply.usage,
        }

    dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    if (dist / "index.html").is_file():
        app.mount("/", StaticFiles(directory=dist, html=True), name="console")
    return app

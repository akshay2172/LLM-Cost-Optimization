"""Protect the sandbox boundary before a student policy sees any candidates."""

import hashlib
import hmac
import json
from dataclasses import asdict, dataclass

from gateway.contracts import Chat, Principal


@dataclass(frozen=True)
class Document:
    chunk_id: str
    revision: str
    content_digest: str


@dataclass(frozen=True)
class Context:
    provider: str
    model_revision: str
    documents: tuple[Document, ...] = ()
    locale: str = "en"
    template_version: str = "v1"
    policy_version: str = "v1"


@dataclass(frozen=True)
class Scope:
    owner: str
    context: str


def make_scope(secret: bytes, principal: Principal, chat: Chat, context: Context) -> Scope:
    """Inputs are trusted server context plus a validated request. Lab key is per run."""

    def tag(kind, value):
        data = json.dumps(
            [kind, value],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
        return hmac.new(secret, data, hashlib.sha256).hexdigest()

    settings = chat.model_dump(exclude={"messages"})
    return Scope(
        owner=tag("owner-v1", principal.model_dump()),
        context=tag(
            "context-v1",
            {
                "history": [m.model_dump() for m in chat.messages[:-1]],
                "settings": settings,
                "resolved": asdict(context),
            },
        ),
    )

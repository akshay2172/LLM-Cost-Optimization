"""The shared text-only request contract. No cache identity comes from its JSON."""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Principal(StrictModel):
    tenant: str = Field(min_length=1)
    app: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    authz_epoch: int = Field(ge=1)


class Message(StrictModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=32000)

    @field_validator("content")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Blank messages are unsupported")
        return value  # Whitespace can change code or quoted text.


class Chat(StrictModel):
    model: str = Field(min_length=1, max_length=100)
    messages: list[Message] = Field(min_length=1, max_length=64)
    max_tokens: int = Field(default=512, ge=1, le=4096)
    temperature: float | None = Field(default=None, ge=0, le=1)
    stream: bool = False

    @model_validator(mode="after")
    def validate_turns(self):
        turns = self.messages[int(self.messages[0].role == "system") :]
        if not turns or turns[-1].role != "user":
            raise ValueError("The last turn must be a user question")
        if any(m.role != ("assistant" if i % 2 else "user") for i, m in enumerate(turns)):
            raise ValueError("Expected alternating user and assistant turns")
        if sum(len(m.content) for m in self.messages) > 64000:
            raise ValueError("Conversation too long for this gateway")
        return self

    @property
    def question(self) -> str:
        return self.messages[-1].content


@dataclass(frozen=True)
class Reply:
    text: str
    finish: str
    usage: dict[str, int] | None = None


class StreamOptions(StrictModel):
    include_usage: bool = False


class GatewayChat(Chat):
    """Only the HTTP transport accepts stream options. Lab cache identity is unchanged."""

    stream_options: StreamOptions | None = None

    @model_validator(mode="after")
    def validate_stream_options(self):
        if self.stream_options is not None and not self.stream:
            raise ValueError("stream_options requires stream=true")
        return self

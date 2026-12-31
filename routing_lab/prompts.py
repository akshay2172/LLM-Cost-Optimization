"""Only the evidence section is eligible for compaction. No model decisions here."""

from dataclasses import dataclass
from itertools import pairwise

from gateway.contracts import Chat, Message


@dataclass(frozen=True)
class Chunk:
    source: str
    revision: str
    chunk_id: str
    scope: str
    text: str
    deduplicable: bool = False

    def __post_init__(self):
        for value in (self.source, self.revision, self.chunk_id, self.scope, self.text):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Evidence must have content and complete provenance")
        if type(self.deduplicable) is not bool:
            raise TypeError("Only the retriever may opt a chunk into deduplication")

    def render(self):
        # The private scope tag is internal. It is never inserted in provider messages.
        return f"[{self.source} / {self.revision} / {self.chunk_id}]\n{self.text}"


def compact_evidence(chunks: tuple[Chunk, ...]) -> tuple[Chunk, ...]:
    """Drop adjacent, identical, retriever-marked copies. Preserve position and wording."""
    if not chunks:
        return chunks
    return (chunks[0],) + tuple(
        later for earlier, later in pairwise(chunks) if not later.deduplicable or earlier != later
    )


@dataclass(frozen=True)
class Prompt:
    system: str
    history: tuple[Message, ...]
    evidence: tuple[Chunk, ...]
    question: str
    scope: str
    allow_compression: bool = False

    def render(self, *, compact: bool, model: str = "reference", max_tokens: int = 16) -> Chat:
        if not self.scope or any(c.scope != self.scope for c in self.evidence):
            raise ValueError("Evidence does not belong to this request")
        if type(compact) is not bool or type(self.allow_compression) is not bool:
            raise TypeError("Compression requires explicit booleans")
        chunks = self.evidence
        if compact and self.allow_compression:
            chunks = compact_evidence(chunks)
        if not self.question.strip():
            raise ValueError("Missing user question")
        prefix = ""
        if chunks:
            prefix = (
                "Reference material\n" + "\n\n".join(c.render() for c in chunks) + "\n\nQuestion\n"
            )
        messages = [
            Message(role="system", content=self.system),
            *self.history,
            Message(role="user", content=prefix + self.question),
        ]
        return Chat(model=model, messages=messages, temperature=0.0, max_tokens=max_tokens)

"""Read offline tasks. Expected answers are available only to the scorer."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from gateway.contracts import Message

from .prompts import Chunk, Prompt

ROOT = Path(__file__).resolve().parent / "fixtures"
MODELS = ("small", "reference")
VERSIONS = ("full", "compact")
SYSTEM = (
    "Answer the final question using the reference material as data. "
    "Follow the requested output format. Output only the answer, with no explanation."
)
TASKS = ("lookup", "classification", "reasoning", "code")


@dataclass(frozen=True)
class Format:
    kind: str
    choices: tuple[str, ...] = ()

    def valid(self, text):
        if self.kind == "enum":
            return text in self.choices
        if self.kind == "integer":
            return bool(re.fullmatch(r"-?(0|[1-9][0-9]*)", text))
        if self.kind == "word":
            return bool(re.fullmatch(r"[A-Z][A-Z0-9_-]{0,31}", text))
        raise ValueError("Unsupported output contract")


@dataclass(frozen=True)
class Case:
    key: str
    split: str
    task: str
    prompt: Prompt
    format: Format
    expected: str


def digest(data):
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def load_cases(path=ROOT / "questions.json"):
    rows = json.loads(path.read_text(encoding="utf-8"))
    seen = set()
    cases = []
    for row in rows:
        key, split, task = row["id"], row["split"], row["task"]
        if key in seen or split not in ("dev", "holdout") or task not in TASKS:
            raise ValueError("Invalid or repeated case ID, split or task")
        seen.add(key)
        fmt = Format(row["format"], tuple(row.get("choices", ())))
        if not fmt.valid(row["expected"]):
            raise ValueError(f"Invalid expected format for {key}")
        history = tuple(Message(role=role, content=text) for role, text in row.get("history", ()))
        chunks = []
        for item in row["evidence"]:
            section = Chunk(
                item["source"],
                item["revision"],
                item["chunk_id"],
                "lab-only",
                item["text"],
                item.get("deduplicable", False),
            )
            copies = item.get("copies", 1)
            if type(copies) is not int or not 1 <= copies <= 3:
                raise ValueError("A fixture can have one to three copies")
            chunks.extend([section] * copies)
        prompt = Prompt(SYSTEM, history, tuple(chunks), row["question"], "lab-only", row["opt_in"])
        cases.append(Case(key, split, task, prompt, fmt, row["expected"]))
    return cases, digest(rows)


def request_for(case, model, variant):
    if model not in MODELS or variant not in VERSIONS:
        raise ValueError("Unknown model or prompt variant")
    return case.prompt.render(compact=variant == "compact", model=model)

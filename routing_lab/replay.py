"""Verify recorded local responses, then replay them without model calls."""

import json
from dataclasses import dataclass
from pathlib import Path

from .corpus import MODELS, ROOT, VERSIONS, Case, digest, load_cases, request_for
from .record import CONFIG, WEIGHTS
from .rules import Constraints, Decision, Option, RequestView, Result, can_retry, decide


@dataclass(frozen=True)
class Recorded:
    case: Case
    outputs: dict[tuple[str, str], Result]

    def view(self, variant):
        from .prompts import compact_evidence

        prompt = self.case.prompt
        chunks = prompt.evidence
        if variant == "compact" and prompt.allow_compression:
            chunks = compact_evidence(chunks)
        return RequestView(
            self.case.task,
            prompt.question,
            prompt.history,
            len(chunks),
            self.case.format,
            CONFIG["max_tokens"],
        )

    def option(self, model, variant):
        # In an offline replay the prompt length is known. It excludes generated output.
        return Option(model, self.outputs[model, variant].input_tokens, CONFIG["context"])


@dataclass(frozen=True)
class Attempt:
    decision: Decision
    variant: str
    outcome: Result


@dataclass(frozen=True)
class Run:
    case: Case
    attempts: tuple[Attempt, ...]

    @property
    def last(self):
        return self.attempts[-1].outcome

    @property
    def correct(self):
        # Only the scorer receives the expected answer. Routing and retries cannot use it.
        return self.last.valid(self.case.format) and self.last.text.strip() == self.case.expected


def load_records(directory: Path = ROOT):
    cases, dataset_hash = load_cases()
    data = {}
    for model in MODELS:
        block = json.loads((directory / f"{model}.json").read_text(encoding="utf-8"))
        if (
            block["dataset"] != dataset_hash
            or block["model"] != model
            or block["sha256"] != WEIGHTS[model][1]
            or block["config"] != CONFIG
        ):
            raise ValueError("Wrong corpus, generation settings or model snapshot")
        if set(block["responses"]) != {c.key for c in cases}:
            raise ValueError("Incomplete or unexpected cases")
        data[model] = block
    if len({block["llama_cpp"] for block in data.values()}) != 1:
        raise ValueError("Use the same inference runtime in paired recordings")
    records = []
    for case in cases:
        outputs = {}
        for model in MODELS:
            variants = data[model]["responses"][case.key]
            if set(variants) != set(VERSIONS):
                raise ValueError("Missing or unexpected prompt variant")
            for variant in VERSIONS:
                response = variants[variant]
                request = request_for(case, model, variant)
                if response["request"] != digest(request.model_dump()):
                    raise ValueError("Rendered request changed. Re-record both arms.")
                output = Result(
                    response["text"],
                    response["finish"],
                    response["input_tokens"],
                    response["output_tokens"],
                )
                if (
                    output.input_tokens == 0
                    or output.output_tokens > request.max_tokens
                    or output.finish not in {"stop", "length"}
                ):
                    raise ValueError("Invalid recorded generation")
                outputs[model, variant] = output
        records.append(Recorded(case, outputs))
    return records


def run_one(record: Recorded, variant: str, limits: Constraints, choose) -> Run:
    if variant not in VERSIONS:
        raise ValueError("Unknown prompt variant")
    view = record.view(variant)
    options = tuple(record.option(m, variant) for m in MODELS)
    decision = decide(view, options, limits, choose)
    first = record.outputs[decision.model, variant]
    attempts = [Attempt(decision, variant, first)]
    if can_retry(view, limits, decision, first, record.option("reference", "full")):
        attempts.append(
            Attempt(
                Decision("reference", "format_retry"), "full", record.outputs["reference", "full"]
            )
        )
    return Run(record.case, tuple(attempts))

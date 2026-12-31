"""Offline replay. Diagnostic baselines never supply an HTTP answer."""

import argparse
import json
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from . import policy
from .dataset import ENCODERS, Trial, replay
from .store import Candidate

# Freeze this before looking at holdout outcomes. Strictly diagnostic.
GRID = tuple(i / 1000 for i in range(700, 1001, 5))


@dataclass(frozen=True)
class Counts:
    total: int
    reusable: int
    correct: int
    wrong: int

    @property
    def accepted(self):
        return self.correct + self.wrong

    @property
    def precision(self):
        return self.correct / self.accepted if self.accepted else None

    @property
    def recall(self):
        return self.correct / self.reusable if self.reusable else None

    @property
    def hit_fraction(self):
        return self.accepted / self.total if self.total else None

    def result(self):
        return {
            **asdict(self),
            "accepted": self.accepted,
            "precision": self.precision,
            "recall": self.recall,
            "hit_fraction": self.hit_fraction,
        }


def grade(trials, choices):
    correct = wrong = reusable = 0
    for trial, choice in zip(trials, choices, strict=True):
        expected = trial.case.expected
        reusable += int(expected is not None)
        if choice is None:
            continue
        if choice not in {c.entry_id for c in trial.candidates}:
            raise ValueError("Decision outside this candidate set")
        # A different answer to a reusable query still counts as a wrong acceptance.
        if choice == expected:
            correct += 1
        else:
            wrong += 1
    return Counts(len(trials), reusable, correct, wrong)


def reference(trials, threshold):
    # Single nearest-neighbor score as a diagnostic control, never a serving policy.
    return [
        t.candidates[0].entry_id
        if t.candidates and t.candidates[0].similarity >= threshold
        else None
        for t in trials
    ]


def sweep(development):
    if not development or any(t.case.split != "dev" or t.case.kind == "exact" for t in development):
        raise ValueError("Calibration requires only non-exact development cases.")
    # Every distinct top score is a decision boundary. A coarse grid alone can miss one.
    boundaries = {t.candidates[0].similarity for t in development if t.candidates}
    return {
        t: grade(development, reference(development, t)) for t in sorted(boundaries.union(GRID))
    }


def select_threshold(counts):
    # Strict lab criterion: no observed wrong answers, at least one correct paraphrase.
    feasible = [(m.correct, t) for t, m in counts.items() if m.correct > 0 and m.wrong == 0]
    return max(feasible)[1] if feasible else None


def learner(trial: Trial):
    # Hide family labels and preserve the candidate interface used by the Phase 1 lab.
    from uuid import uuid4

    translated = {uuid4().hex: c for c in trial.candidates}
    opaque = tuple(Candidate(ident, c.question, c.similarity) for ident, c in translated.items())
    choice = policy.choose(trial.case.question, opaque)
    if choice is None:
        return None
    if not isinstance(choice, str) or choice not in translated:
        raise ValueError("choose() must return a supplied ID or None")
    return translated[choice].entry_id


def summarize(trials, choices):
    scores = grade(trials, choices).result()
    errors = Counter()
    details = []
    for trial, choice in zip(trials, choices, strict=True):
        if choice is None or choice == trial.case.expected:
            continue
        candidate = next(c for c in trial.candidates if c.entry_id == choice)
        errors[trial.case.kind] += 1
        details.append(
            {
                "query_id": trial.case.key,
                "kind": trial.case.kind,
                "question": trial.case.question,
                "retrieved": candidate.question,
                "similarity": candidate.similarity,
            }
        )
    return {
        **scores,
        "wrong_by_kind": dict(errors),
        "errors": sorted(details, key=lambda d: -d["similarity"]),
    }


def assess(trials, split, cutoff):
    group = [t for t in trials if t.case.split == split]
    semantic = [t for t in group if t.case.kind != "exact"]
    exact = [t for t in group if t.case.kind == "exact"]
    decisions = [learner(t) for t in semantic]
    positive = [t for t in semantic if t.case.expected is not None]
    retrieved = sum(t.case.expected in {c.entry_id for c in t.candidates} for t in positive)
    result = {
        "exact_control_count": len(exact),
        "expected_answer_in_top_k": [retrieved, len(positive)],
        "learner_exact": summarize(exact, [learner(t) for t in exact]),
        "learner": summarize(semantic, decisions),
        "cosine_0.92": summarize(semantic, reference(semantic, 0.92)),
    }
    if cutoff is not None:
        result["chosen_cosine"] = summarize(semantic, reference(semantic, cutoff))
    return result


def report(encoder, holdout=False, directory=None):
    path = directory / f"rankings-{encoder}.json" if directory else None
    trials = replay(encoder, path)
    development = [t for t in trials if t.case.split == "dev" and t.case.kind != "exact"]
    curve = sweep(development)
    cutoff = select_threshold(curve)
    result = {
        "encoder": encoder,
        "threshold": cutoff,
        "sweep": {f"{k:.3f}": curve[k].result() for k in GRID},
        "boundaries_evaluated": len(curve),
        "dev": assess(trials, "dev", cutoff),
    }
    if holdout:
        result["holdout"] = assess(trials, "holdout", cutoff)
    return result


def pct(v):
    return f"{100 * v:.1f}%" if v is not None else "n/a"


def display(result, details):
    print("Encoder", result["encoder"])
    print("Development sweep excludes exact repeats.")
    print("cutoff   accepted   correct   wrong   precision   recall")
    for key in ["0.800", "0.850", "0.900", "0.920", "0.950", "0.980", "0.990", "0.995", "1.000"]:
        m = result["sweep"][key]
        print(
            f"{key}    {m['accepted']:8}   {m['correct']:7}   {m['wrong']:5}   "
            f"{pct(m['precision']):>9}   {pct(m['recall']):>6}"
        )
    print(
        "Development choice:",
        result["threshold"]
        if result["threshold"] is not None
        else "abstain; no nonempty threshold met the zero-error rule",
    )
    for split in ("dev", "holdout"):
        if split not in result:
            continue
        group = result[split]
        found, total = group["expected_answer_in_top_k"]
        print(f"{split} | intended answer retrieved for {found}/{total} paraphrases")
        for k in ("cosine_0.92", "chosen_cosine", "learner", "learner_exact"):
            if k not in group:
                continue
            r = group[k]
            print(
                f"  {k:16} {r['accepted']}/{r['total']} accepted, {r['wrong']} wrong, "
                f"precision {pct(r['precision'])}, recall {pct(r['recall'])}"
            )
            if details:
                for error in r["errors"][:3]:
                    print(f"    {error['kind']} ({error['similarity']:.4f}): {error['question']}")
                    print(f"      retrieved: {error['retrieved']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--encoder", choices=[*ENCODERS, "both"], default="l6")
    parser.add_argument(
        "--holdout", action="store_true", help="Score a frozen policy on separate families"
    )
    parser.add_argument(
        "--details", action="store_true", help="Show the three highest-scoring wrong choices"
    )
    parser.add_argument("--from-dir", type=Path, help="Directory containing fresh ranking JSON")
    parser.add_argument("--json", type=Path, help="Write a new replay report file")
    args = parser.parse_args()
    labels = ENCODERS if args.encoder == "both" else [args.encoder]
    output = {k: report(k, args.holdout, args.from_dir) for k in labels}
    for obj in output.values():
        display(obj, args.details)
    if args.json:
        with args.json.open("x", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2)

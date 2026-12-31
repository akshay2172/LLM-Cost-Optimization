"""Paired offline evaluation for route decisions and evidence deduplication."""

import argparse
import json
from pathlib import Path

from . import policy
from .corpus import ROOT, TASKS, request_for
from .replay import load_records, run_one
from .rules import Constraints


def summary(rows):
    attempts = [a for row in rows for a in row.attempts]
    return {
        "cases": len(rows),
        "correct": sum(row.correct for row in rows),
        "invalid_format": sum(not r.last.valid(r.case.format) for r in rows),
        "calls": len(attempts),
        "small_calls": sum(a.decision.model == "small" for a in attempts),
        "reference_calls": sum(a.decision.model == "reference" for a in attempts),
        "abstentions": sum(r.attempts[0].decision.reason == "abstained" for r in rows),
        "retries": sum(len(r.attempts) - 1 for r in rows),
        "input_tokens": sum(a.outcome.input_tokens for a in attempts),
        "output_tokens": sum(a.outcome.output_tokens for a in attempts),
    }


def compare(baseline, proposed):
    wins, losses, changed = [], [], []
    for a, b in zip(baseline, proposed, strict=True):
        if a.case != b.case:
            raise ValueError("Paired comparisons require identical questions in the same order")
        if a.last.text.strip() != b.last.text.strip() or a.last.finish != b.last.finish:
            changed.append(a.case.key)
        if a.correct and not b.correct:
            losses.append(a.case.key)
        if b.correct and not a.correct:
            wins.append(a.case.key)
    before, after = summary(baseline), summary(proposed)
    return {
        "wins": wins,
        "losses": losses,
        "changed": changed,
        "input_tokens_removed": before["input_tokens"] - after["input_tokens"],
        "output_token_delta": after["output_tokens"] - before["output_tokens"],
        "no_observed_regressions": not losses,
    }


def run_arms(records, choose):
    def generate(variant, limits, fn=choose):
        return [run_one(row, variant, limits, fn) for row in records]

    # These controls measure fixed assignments, not an implemented task classifier.
    pinned_arms = {
        f"{m}_{v}": generate(v, Constraints(requested=m))
        for m in ("reference", "small")
        for v in ("full", "compact")
    }
    retry_limits = Constraints(allow_second_attempt=True, replay_safe=True)
    pinned_arms["small_then_check"] = generate(
        "full", retry_limits, lambda _view, _eligible: "small"
    )
    pinned_arms["policy_full"] = generate("full", Constraints())
    pinned_arms["policy_retry"] = generate("full", retry_limits)
    pinned_arms["policy_compact"] = generate("compact", retry_limits)
    return pinned_arms


def table_for(records, choose):
    arms = run_arms(records, choose)
    base = arms["reference_full"]
    rows = {}
    for name, arm in arms.items():
        rows[name] = summary(arm) | {"vs_reference_full": compare(base, arm)}
    compression = {}
    for model in ("small", "reference"):
        full, compact = arms[f"{model}_full"], arms[f"{model}_compact"]
        changed = [
            i
            for i, r in enumerate(full)
            if request_for(r.case, model, "full") != request_for(r.case, model, "compact")
        ]
        untouched = set(range(len(full))) - set(changed)
        compression[model] = compare(full, compact) | {
            "changed_prompts": len(changed),
            "changed_subset_full": summary([full[i] for i in changed]),
            "changed_subset_compact": summary([compact[i] for i in changed]),
            "unchanged_control_drift": [
                full[i].case.key for i in sorted(untouched) if full[i].last != compact[i].last
            ],
        }
    details = []
    for i, r in enumerate(base):
        details.append(
            {
                "id": r.case.key,
                "task": r.case.task,
                "expected": r.case.expected,
                "question": r.case.prompt.question,
                "decisions": {
                    n: {
                        "models": [a.decision.model for a in seq[i].attempts],
                        "reasons": [a.decision.reason for a in seq[i].attempts],
                        "response": seq[i].last.text,
                        "finish": seq[i].last.finish,
                        "correct": seq[i].correct,
                    }
                    for n, seq in arms.items()
                },
            }
        )
    by_task = {}
    for task in TASKS:
        if not any(r.case.task == task for r in base):
            continue
        groups = {n: [r for r in runs if r.case.task == task] for n, runs in arms.items()}
        by_task[task] = {
            n: summary(batch) | {"vs_reference_full": compare(groups["reference_full"], batch)}
            for n, batch in groups.items()
        }
    return {"arms": rows, "compression": compression, "tasks": by_task, "details": details}


def report(directory=ROOT, holdout=False, choose=None):
    records = load_records(directory)
    splits = ("dev", "holdout") if holdout else ("dev",)
    return {
        split: table_for(
            [row for row in records if row.case.split == split],
            policy.choose_model if choose is None else choose,
        )
        for split in splits
    }


def display(split, results, details):
    print(f"\n{split.upper()} | Local paired replay | strict answer match")
    print("variant             correct  losses  gains  small  ref  retry   input  output")
    for key, r in results["arms"].items():
        vs = r["vs_reference_full"]
        print(
            f"{key:19} {r['correct']:2}/{r['cases']:<3} {len(vs['losses']):6} {len(vs['wins']):6} "
            f"{r['small_calls']:6} {r['reference_calls']:4} {r['retries']:6} "
            f"{r['input_tokens']:7} {r['output_tokens']:6}"
        )
    print("Losses and gains count individual changes against the full reference prompts.")
    print("\nTask                 reference      small    policy with retry")
    for task, groups in results["tasks"].items():
        numbers = [
            f"{groups[n]['correct']}/{groups[n]['cases']}"
            for n in ["reference_full", "small_full", "policy_retry"]
        ]
        print(f"{task:18} {numbers[0]:>10} {numbers[1]:>10} {numbers[2]:>20}")
    print("\nCompression compared within each model")
    for name, delta in results["compression"].items():
        original = results["arms"][name + "_full"]["input_tokens"]
        removed = delta["input_tokens_removed"]
        print(
            f"{name}: {removed}/{original} input tokens removed ({removed / original:.1%}), "
            f"{len(delta['losses'])} losses, {len(delta['wins'])} gains, "
            f"{len(delta['unchanged_control_drift'])} control discrepancies"
        )
    if details:
        for case in results["details"]:
            answers = case["decisions"]
            if any(
                answers[n]["correct"] != answers["reference_full"]["correct"]
                for n in (
                    "small_full",
                    "reference_compact",
                    "small_compact",
                    "policy_retry",
                    "policy_compact",
                )
            ):
                print(f"\n{case['id']} | {case['question']} | expected {case['expected']}")
                for n in (
                    "reference_full",
                    "small_full",
                    "reference_compact",
                    "small_compact",
                    "policy_retry",
                    "policy_compact",
                ):
                    print(f"  {n:18} {answers[n]['response']!r}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--holdout", action="store_true", help="Include separate held-out questions")
    p.add_argument("--details", action="store_true", help="Inspect paired disagreements")
    p.add_argument(
        "--from-dir", type=Path, default=ROOT, help="Folder containing a new pair of recordings"
    )
    p.add_argument("--json", type=Path, help="Write a new report. Existing files are preserved.")
    args = p.parse_args()
    result = report(args.from_dir, args.holdout)
    for split, values in result.items():
        display(split, values, args.details)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        with args.json.open("x", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)

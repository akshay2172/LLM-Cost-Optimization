"""Paired diagnostics over the Phase 2 topic split. No training on held-out cases."""

from collections import Counter

from cache_lab.dataset import SPLITS, replay
from cache_lab.evaluate import grade, reference, select_threshold, sweep

FIXED = 0.92


def check_pair(left, right):
    for a, b in zip(left, right, strict=True):
        if a.case != b.case or not a.candidates or not b.candidates:
            raise ValueError("Missing or unpaired trials")
    if len({t.case.key for t in left}) != len(left):
        raise ValueError("Duplicate input ID")


def semantic(trials, split):
    return [t for t in trials if t.case.split == split and t.case.kind != "exact"]


def calibration(trials):
    development = semantic(trials, "dev")
    curve = sweep(development)
    cutoff = select_threshold(curve)
    held = semantic(trials, "holdout")
    return {
        "development_non_exact": len(development),
        "tested_cutoffs": len(curve),
        "selected_threshold": cutoff,
        "holdout_at_selected": None
        if cutoff is None
        else grade(held, reference(held, cutoff)).result(),
    }


def overlap(left, right):
    old = reference(left, FIXED)
    new = reference(right, FIXED)
    by_change = Counter()
    changed = []
    for before, after, a, b in zip(left, right, old, new, strict=True):
        if a == b:
            by_change["both_abstain" if a is None else "same_answer"] += 1
            continue
        kind = "new_only" if a is None else ("old_only" if b is None else "different_answer")
        by_change[kind] += 1
        changed.append(
            {
                "id": before.case.key,
                "change": kind,
                "expected": before.case.expected,
                "old_choice": a,
                "new_choice": b,
                "old_top_score": round(before.candidates[0].similarity, 6),
                "new_top_score": round(after.candidates[0].similarity, 6),
            }
        )
    return {
        "non_exact": len(left),
        "top_one_changed": sum(
            a.candidates[0].entry_id != b.candidates[0].entry_id
            for a, b in zip(left, right, strict=True)
        ),
        "old": grade(left, old).result(),
        "new": grade(right, new).result(),
        "paired": {
            key: by_change[key]
            for key in ("both_abstain", "same_answer", "old_only", "new_only", "different_answer")
        },
        "changed": changed,
    }


def compare(left, right):
    check_pair(left, right)
    result = {"diagnostic_threshold": FIXED, "old": calibration(left), "new": calibration(right)}
    for split in SPLITS:
        result[split] = overlap(semantic(left, split), semantic(right, split))
    return result


def replay_pair():
    return compare(replay("l6"), replay("l3"))

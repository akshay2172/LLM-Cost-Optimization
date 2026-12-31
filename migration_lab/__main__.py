"""Review the saved run, repeat a Redis rehearsal, or use both CPU models."""

import argparse
import asyncio
import json
from pathlib import Path

from .comparison import replay_pair
from .run import check, live

MEASUREMENTS = Path(__file__).resolve().parents[1] / "measurements"


def saved():
    record = json.loads((MEASUREMENTS / "migration.json").read_text(encoding="utf-8"))
    # Independent Phase 2 recordings can differ slightly in floating point scores.
    reference = replay_pair()
    compare = record["comparison"]
    for split in ("dev", "holdout"):
        for name in ("non_exact", "top_one_changed", "old", "new", "paired"):
            check(compare[split][name] == reference[split][name], "Paired results diverged")
    for name in ("old", "new"):
        check(
            compare[name]["selected_threshold"] == reference[name]["selected_threshold"],
            "Calibration changed",
        )
    return record


def display(report):
    old, new = report["spaces"]
    print("Embedding dimensions", old["dimensions"], "->", new["dimensions"])
    print("Approved entries", report["records"], "| paired questions", report["paired_queries"])
    print(
        "Backfill writes",
        report["backfill"]["written"],
        "| repeat embedding inputs",
        report["repeat"]["embedded"],
    )
    for action in ("cutover", "rollback"):
        m = report[action]
        print(
            f"{action:9} {m['correct']}/{m['in_flight']} exact probes recovered after route change"
        )
    comp = report["comparison"]
    if comp:
        print(
            "Fixed cosine threshold",
            comp["diagnostic_threshold"],
            "| holdout excluding exact repeats",
        )
        print("encoder    selected on dev    correct   wrong   precision")
        held = comp["holdout"]
        for name, label in (("old", "L6"), ("new", "L3")):
            row = held[name]
            threshold = comp[name]["selected_threshold"]
            value = "abstain" if threshold is None else f"{threshold:.6f}"
            precision = "n/a" if row["precision"] is None else f"{row['precision']:.1%}"
            print(f"{label:10} {value:>15} {row['correct']:10} {row['wrong']:7} {precision:>11}")
        print(
            "Changed decisions",
            len(held["changed"]),
            "| changed nearest IDs",
            held["top_one_changed"],
        )
    else:
        print("Synthetic vectors only. No semantic quality estimate.")
    print("Candidate retrieval only. HTTP semantic serving remains disabled.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    variant = parser.add_mutually_exclusive_group()
    variant.add_argument(
        "--redis", action="store_true", help="Exercise synthetic 3-to-5 vector migration"
    )
    variant.add_argument(
        "--models", action="store_true", help="Run both pinned CPU models with Redis"
    )
    parser.add_argument(
        "--json", type=Path, help="Save to a new file without overwriting another run"
    )
    args = parser.parse_args()
    if args.json and args.json.exists():
        parser.error("Choose a new output path")
    if args.redis or args.models:
        print("Running an isolated Redis rehearsal")
        result = asyncio.run(live(args.models))
    else:
        print("Saved two-model run checked against Phase 2 rankings")
        result = saved()
    display(result)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        with args.json.open("x", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
            f.write("\n")


if __name__ == "__main__":
    main()

"""Inspect a full prompt, the exact changes, and all four model outputs for one case."""

import argparse
from difflib import unified_diff

from .corpus import MODELS, VERSIONS, request_for
from .replay import load_records


def explain(record):
    case = record.case
    full, compact = (request_for(case, "reference", v) for v in VERSIONS)
    print(f"{case.key}  |  {case.split}  |  {case.task}")
    print("\nFull input")
    for m in full.messages:
        print(f"[{m.role}]\n{m.content}")
    diff = list(
        unified_diff(
            full.question.splitlines(),
            compact.question.splitlines(),
            fromfile="original evidence and request",
            tofile="compact evidence and request",
            lineterm="",
        )
    )
    print("\nChanges")
    print("\n".join(diff) if diff else "No changes. The original prompt was preserved.")
    print(f"\nExpected answer: {case.expected!r}")
    for slot in MODELS:
        for variant in VERSIONS:
            result = record.outputs[slot, variant]
            print(
                f"{slot:10} {variant:7} | input {result.input_tokens:4} | "
                f"output {result.output_tokens:3} | {result.finish:8} | {result.text!r}"
            )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("case", nargs="?", help="Omit to list available cases")
    ap.add_argument("--holdout", action="store_true", help="Include reserved questions")
    args = ap.parse_args()
    index = {r.case.key: r for r in load_records() if r.case.split == "dev" or args.holdout}
    if args.case is None:
        for name, r in index.items():
            print(f"{name:15} {r.case.task:15} {r.case.split}")
    elif args.case not in index:
        ap.error("No such case in the selected split.")
    else:
        explain(index[args.case])

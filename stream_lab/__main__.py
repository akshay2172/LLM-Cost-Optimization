"""Run ten synthetic provider interactions without credentials or external services."""

import argparse
import asyncio
import json
from pathlib import Path

from .replay import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    rows = asyncio.run(run())
    print("Synthetic HTTP fixtures, no paid traffic")
    print(
        "case            HTTP  terminal                   ledger      calls    in   out   missing"
    )
    for name, row in rows.items():
        inp = row["input"] if row["input"] is not None else "?"
        out = row["output"] if row["output"] is not None else "?"
        print(
            f"{name:15} {row['http']:4}  {row['terminal']:26} {row['ledger']:10}"
            f" {row['attempts']:6} {inp:5} {out:5} {row['missing_usage']:9}"
        )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        with args.json.open("x", encoding="utf-8") as file:
            json.dump(rows, file, indent=2)
            file.write("\n")


if __name__ == "__main__":
    main()

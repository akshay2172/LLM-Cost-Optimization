"""Measure isolated, synthetic requests with no paid model traffic."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from .benchmark import display, experiment


def save(path, result):
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
            f.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--redis", action="store_true", help="Include Redis Search and leased misses"
    )
    parser.add_argument("--model-dir", type=Path, help="Local Phase 2 MiniLM L6 model folder")
    parser.add_argument("--samples", type=int, default=400)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--workers", type=int, default=2, help="Maximum in-flight encoder calls")
    parser.add_argument("--stub-ms", type=int, default=20)
    parser.add_argument("--budget-ms", type=int, default=25)
    parser.add_argument(
        "--deferred", action="store_true", help="Also compare bounded background searches"
    )
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    if args.deferred and not args.redis:
        parser.error("Use --redis with --deferred")
    if args.model_dir and not args.redis:
        parser.error("Use --redis with --model-dir")
    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0") if args.redis else None
    result = asyncio.run(
        experiment(
            url,
            args.model_dir,
            samples=args.samples,
            concurrency=args.concurrency,
            workers=args.workers,
            delay_ms=args.stub_ms,
            budget_ms=args.budget_ms,
            deferred=args.deferred,
        )
    )
    display(result)
    save(args.json, result)


if __name__ == "__main__":
    main()

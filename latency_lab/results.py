"""Read and validate the recorded lab observations. Only uses the standard library."""

import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "measurements"
OUTCOMES = ("searched", "marker", "saturated", "redis_error", "timeout", "encoder_or_data_error")


def validate(run):
    n = run["settings"]["samples_per_arm"]
    for name, arm in run["arms"].items():
        values = sorted(arm["samples_ms"])
        if len(values) != n or arm["calls"] != n or arm["requests"] != n:
            raise ValueError("Forced misses were dropped or collapsed")
        if not all(math.isfinite(v) and v >= 0 for v in values):
            raise ValueError("Bad latency")
        for q in (50, 95, 99):
            measured = round(values[(q * n + 99) // 100 - 1], 3)
            if measured != arm["latency_ms"][f"p{q}"]:
                raise ValueError(f"Incorrect p{q} in {name}")
        if "probe" in arm:
            counts = arm["probe"]
            if counts["checks"] != n or sum(counts.get(key, 0) for key in OUTCOMES) != n:
                raise ValueError("Incomplete probe outcomes")
    return run


def read(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def show(run):
    s = run["settings"]
    print(
        f"\n{s['samples_per_arm']} forced misses per mode | concurrency {s['concurrency']} | "
        f"encoder threads {s['workers']} | {s['probe_budget_ms']} ms lookup budget"
    )
    print("mode            p50 ms   p95 ms   p99 ms     search    timeout   saturated")
    for name, row in run["arms"].items():
        q = row["latency_ms"]
        counts = row.get("probe", {})
        cols = [
            str(counts.get(k, 0)) if counts else "-" for k in ("searched", "timeout", "saturated")
        ]
        print(
            f"{name:14}{q['p50']:8.2f} {q['p95']:8.2f} {q['p99']:8.2f}"
            f"{cols[0]:>11}{cols[1]:>11}{cols[2]:>12}"
        )
    print("The slow case injects 60 ms into an optional check with an 8 ms deadline.")


if __name__ == "__main__":
    for filename in ("misses.json", "pressure.json", "background.json"):
        show(validate(read(filename)))
    bursts = read("workers.json")
    for name, case in bursts.items():
        print(
            f"{name}: {case['submitted']} submitted, {case['completed']} completed, "
            f"{case['provider_starts']} provider starts, {case['takeovers']} takeovers."
        )

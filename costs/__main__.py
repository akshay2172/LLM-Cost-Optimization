"""Run the offline experiment or operate the local ledger. See README.md."""

import argparse
import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

from .examples import RATES, groups
from .ledger import Event, Overhead, summarize
from .outbox import Outbox


def money(amount):
    return "unknown" if amount is None else format(amount, ".12f").rstrip("0").rstrip(".") or "0"


def show(rows, as_json):
    if as_json:

        def serialize(v):
            return money(v) if isinstance(v, Decimal) else v.isoformat()

        print(json.dumps(rows, default=serialize, indent=2))
    elif rows:
        print(
            "UTC day     scenario                     req  hits  retry    baseline      known    overhead        net  unknown  losses"
        )
        for r in rows:
            losses = str(r["quality_losses"]) if r["assessed"] else "-"
            print(
                f"{r['day']}  {r['scenario']:27} {r['requests']:4} {r['hits']:5} "
                f"{r['retries']:6} {money(r['baseline_usd']):>11} {money(r['known_calls_usd']):>10} "
                f"{money(r['overhead_usd']):>11} {money(r['net_usd']):>10} {r['unknown_calls']:8} {losses:>7}"
            )
        print(
            "USD. Known covers priced attempts. Unknown counts unpriced attempts. Losses compare paired answers."
        )
    else:
        print("No matching records.")


def outbox():
    if not (path := os.getenv("GATEWAY_COST_OUTBOX")):
        raise SystemExit("Set GATEWAY_COST_OUTBOX to the gateway's SQLite path.")
    return Outbox(path)


def connection():
    import psycopg

    if not (dsn := os.getenv("COST_DATABASE_URL")):
        raise SystemExit("Set COST_DATABASE_URL for the ledger CLI.")
    return psycopg.connect(dsn, autocommit=True, connect_timeout=5)


def experiment(args):
    runs = list(groups(split=args.split, label=args.label, rates=args.rates))
    rows = [
        dict(
            scenario=cost.scenario,
            day=cost.day,
            assessed=sum(e.correct is not None for e in events),
            **summarize(events, cost),
        )
        for events, cost in runs
    ]
    if args.write:
        from .postgres import allocate, ingest, report

        with connection() as conn, conn.transaction():
            for (events, cost), expected in zip(runs, rows, strict=True):
                for e in events:
                    ingest(conn, e)
                allocate(conn, cost)
                (actual,) = report(conn, cost.tenant, scenario=cost.scenario, day=cost.day)
                if any(actual[k] != v for k, v in expected.items()):
                    raise ValueError("SQL reconciliation failed. Rolling back the experiment.")
    if not args.json:
        print("Scenario estimates using example rates. Never add rows across alternatives.")
    show(rows, args.json)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="command", required=True)
    demo = cmd.add_parser("demo", help="Replay examples without external services")
    demo.add_argument("--split", choices=("dev", "holdout"), help="Include Phase 3 recordings")
    demo.add_argument("--label", default="", help="New identifier when testing a revised policy")
    demo.add_argument("--rates", type=Path, default=RATES)
    demo.add_argument(
        "--write", action="store_true", help="Save and reconcile all scenarios in PostgreSQL"
    )
    demo.add_argument("--json", action="store_true")
    cmd.add_parser("init", help="Install schema in the configured database")
    cmd.add_parser("status", help="Count pending and completed outbox records")
    flush = cmd.add_parser("flush", help="Commit one batch to PostgreSQL")
    flush.add_argument("--limit", type=int, default=500)
    load = cmd.add_parser("load", help="Load one trusted event or daily overhead JSON file")
    load.add_argument("kind", choices=("event", "overhead"))
    load.add_argument("path", type=Path)
    report = cmd.add_parser("report", help="Inspect one tenant in PostgreSQL")
    report.add_argument("--tenant", required=True)
    report.add_argument("--day", type=date.fromisoformat)
    report.add_argument("--scenario")
    report.add_argument(
        "--models", action="store_true", help="Show actual attempts grouped by model as JSON"
    )
    report.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if args.command == "demo":
        return experiment(args)
    if args.command == "status":
        print(json.dumps(outbox().status()))
        return
    from . import postgres

    with connection() as conn:
        if args.command == "init":
            postgres.initialize(conn)
            print("Ledger schema verified.")
        elif args.command == "report":
            rows = postgres.report(
                conn, args.tenant, models=args.models, scenario=args.scenario, day=args.day
            )
            show(rows, args.json or args.models)
        elif args.command == "flush":
            box = outbox()
            print(json.dumps({"delivered": box.flush(conn, args.limit), **box.status()}))
        elif args.command == "load":
            data = args.path.read_bytes()
            if args.kind == "event":
                inserted = postgres.ingest(conn, Event.model_validate_json(data))
            else:
                inserted = postgres.allocate(conn, Overhead.model_validate_json(data))
            print("Inserted." if inserted else "Already recorded.")


if __name__ == "__main__":
    main()

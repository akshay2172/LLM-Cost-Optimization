"""Real PostgreSQL 16+ tests. Only the random database created here is removed."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from costs.examples import costs, groups, identity
from costs.ledger import Event, Line, summarize
from costs.outbox import Outbox
from costs.postgres import DDL, Conflict, allocate, ingest, initialize, report

URL = os.getenv("TEST_COST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not URL, reason="Set TEST_COST_DATABASE_URL to run PostgreSQL tests"
)


@pytest.fixture(scope="module")
def dbname():
    name = "gateway_test_" + uuid4().hex
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            with psycopg.connect(URL, dbname=name, autocommit=True) as conn:
                initialize(conn)
                initialize(conn)
            yield name
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@pytest.fixture
def db(dbname):
    with psycopg.connect(URL, dbname=dbname, autocommit=True) as conn:
        with conn.transaction(force_rollback=True):
            yield conn


def scenario(index=0, label=""):
    return list(groups(label=label))[index]


def add(conn, events, cost):
    for e in events:
        ingest(conn, e)
    allocate(conn, cost)


def test_numeric_reconciliation_and_no_join_fanout(db):
    for events, h in groups(split="holdout"):
        add(db, events, h)
        add(db, events, h)
        (row,) = report(db, h.tenant, scenario=h.scenario, day=h.day)
        assert type(row["unknown_calls"]) is int
        for key, expected in summarize(events, h).items():
            assert row[key] == expected, (h.scenario, key)
        if row["net_usd"] is not None:
            assert row["net_usd"] == (
                row["cache_credit_usd"]
                + row["route_credit_usd"]
                + row["compression_credit_usd"]
                - row["extra_generation_usd"]
                - row["known_embedding_usd"]
                - row["known_other_usd"]
                - row["overhead_usd"]
            )
    by_model = report(db, "lab", models=True, scenario="paid_retry")
    assert len(by_model) == 2
    assert sum(r["attempts"] for r in by_model) == 6
    assert sum(r["known_usd"] for r in by_model) == Decimal("0.0306")
    assert sum(r["unsuccessful"] for r in by_model) == 1
    assert report(db, "lab", scenario="missing_usage")[0]["net_usd"] is None
    db.execute(DDL.with_name("analytics.sql").read_text(encoding="utf-8"))


def test_missing_baseline_and_missing_or_idle_overhead(db):
    events, h = scenario()
    r = events[0].model_copy(update={"baseline": None, "method": "missing"})
    ingest(db, r)
    (row,) = report(db, "lab", scenario=h.scenario)
    assert row["missing_baselines"] == 1 and row["baseline_usd"] is None
    assert row["total_usd"] is row["net_usd"] is row["overhead_usd"] is None
    allocate(db, h)
    (row,) = report(db, "lab", scenario=h.scenario)
    assert row["total_usd"] == Decimal("0.0006") and row["net_usd"] is None
    idle = costs("empty", compute="0.10")
    allocate(db, idle)
    (row,) = report(db, "lab", scenario="empty")
    assert row["requests"] == 0 and row["net_usd"] == Decimal("-0.10")


def test_duplicate_or_conflicting_events(db):
    events, h = scenario()
    r = events[0]
    assert ingest(db, r) and not ingest(db, r)
    with pytest.raises(Conflict):
        ingest(db, r.model_copy(update={"app": "different"}))
    assert allocate(db, h) and not allocate(db, h)
    with pytest.raises(Conflict):
        allocate(db, costs(h.scenario))
    assert report(db, "lab", scenario=h.scenario)[0]["requests"] == 1


@pytest.mark.parametrize("same_version", [False, True])
def test_bad_rate_rolls_back_request_and_preserves_old_estimate(db, same_version):
    events, h = scenario()
    hit, miss, _ = events
    ingest(db, hit)
    card = miss.baseline.card
    other = card.model_copy(
        update={"version": card.version if same_version else "alt", "input": Decimal("231")}
    )
    different = miss.model_copy(
        update={"baseline": miss.baseline.model_copy(update={"card": other})}
    )
    with pytest.raises(Conflict):
        ingest(db, different)
    (row,) = report(db, "lab", scenario=h.scenario)
    assert row["requests"] == 1 and row["baseline_usd"] == Decimal("0.01")


def test_utc_rollup_counts_invoice_failed_shadow_and_extra_costs_once(db):
    options = identity("failed", 1)
    options["started"] = datetime.fromisoformat("2026-01-16T01:00:00+05:30")
    attempts = tuple(
        Line(
            provider="lab",
            model="any",
            operation=op,
            invoice_usd="0.0001",
            outcome="failed" if op == "generate" else "ok",
        )
        for op in ["compress", "route", "validate", "shadow", "embed", "generate"]
    )
    e = Event(**options, status="failed", method="no_credit", attempts=attempts)
    add(db, [e], costs("failed"))
    (row,) = report(db, "lab", scenario="failed")
    assert row["day"] == e.day and row["failed"] == 1
    assert row["invoice_calls"] == row["missing_usage"] == 6 and row["unknown_calls"] == 0
    assert row["net_usd"] == Decimal("-0.0006")
    assert row["known_other_usd"] == Decimal("0.0004")
    assert row["extra_generation_usd"] == Decimal("0.0001")


def test_rls_is_enforced_for_each_relation_and_invoker_view(db):
    events, h = scenario()
    add(db, events, h)
    add(
        db,
        [e.model_copy(update={"tenant": "another"}) for e in events],
        h.model_copy(update={"tenant": "another"}),
    )
    assert report(db, "another", scenario="standard")[0]["requests"] == 3
    # Use a fresh role for this transaction. Avoid colliding with persistent roles.
    tenant = "r" + uuid4().hex
    role = "gw_read_" + tenant
    add(
        db,
        [e.model_copy(update={"tenant": tenant}) for e in events],
        h.model_copy(update={"tenant": tenant}),
    )
    db.execute(DDL.with_name("reader.sql").read_text(encoding="utf-8").replace("gw_read_lab", role))
    db.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
    db.execute("SELECT set_config('app.tenant_id','another',true)")
    for relation in [
        "requests",
        "cost_lines",
        "attempts",
        "overhead",
        "per_request",
        "daily",
        "by_model",
    ]:
        assert db.execute(
            sql.SQL("SELECT DISTINCT tenant_id FROM gateway_cost.{}").format(
                sql.Identifier(relation)
            )
        ).fetchall() == [(tenant,)]
    assert report(db, "another") == [] and report(db, "lab") == []
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
        db.execute("DELETE FROM gateway_cost.overhead")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
        db.execute("SELECT * FROM gateway_cost.rate_cards")


def test_composite_foreign_key_and_unknown_amount_invariants(db):
    events, _ = scenario()
    ingest(db, events[0])
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        db.execute("UPDATE gateway_cost.cost_lines SET tenant_id='third'")
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        db.execute("UPDATE gateway_cost.cost_lines SET usd=NULL")


def test_concurrent_replay(dbname):
    events, h = scenario(label="parallel")

    def attempt(_):
        with psycopg.connect(URL, dbname=dbname, autocommit=True) as c:
            return ingest(c, events[1])

    with ThreadPoolExecutor(max_workers=4) as workers:
        assert sum(workers.map(attempt, range(8))) == 1
    with psycopg.connect(URL, dbname=dbname, autocommit=True) as conn:
        (row,) = report(conn, "lab", scenario=h.scenario)
        assert row["requests"] == 1 and row["known_calls_usd"] == Decimal("0.0102")


def enqueue(outbox, events):
    for e in events:
        outbox.reserve(e.request_id, e.tenant, e.app, e.started, "lab", "reference")
        outbox.finish(e)


def test_commit_before_ack_and_crash_redelivery(dbname, tmp_path):
    events, h = scenario(label="resend")
    box = Outbox(tmp_path / "q.sqlite", create=True)
    enqueue(box, events)
    with psycopg.connect(URL, dbname=dbname, autocommit=True) as conn:
        add(conn, events, h)  # A prior database commit left the outbox intact.
        with conn.transaction(), pytest.raises(ValueError):
            box.flush(conn)
        assert box.flush(conn, limit=2) == 2 and box.status()["ready"] == 1
        assert Outbox(box.path).flush(conn) == 1 and box.flush(conn) == 0
        (row,) = report(conn, "lab", scenario=h.scenario)
        assert row["net_usd"] == Decimal("0.009") and row["requests"] == 3


def test_rollback_preserves_entire_local_batch(dbname, tmp_path):
    events, h = scenario(label="retry")
    box = Outbox(tmp_path / "q.sqlite", create=True)
    enqueue(box, events)
    with psycopg.connect(URL, dbname=dbname, autocommit=True) as conn:
        ingest(conn, events[-1].model_copy(update={"app": "conflict"}))
        with pytest.raises(Conflict):
            box.flush(conn)
        assert box.status()["ready"] == 3
        assert report(conn, "lab", scenario=h.scenario)[0]["requests"] == 1


def test_outage_strands_no_acknowledged_events(dbname, tmp_path):
    events, h = scenario(label="outage")
    box = Outbox(tmp_path / "q.sqlite", create=True)
    enqueue(box, events)
    closed = psycopg.connect(URL, dbname=dbname, autocommit=True)
    closed.close()
    with pytest.raises((psycopg.Error, ValueError)):
        box.flush(closed)
    assert box.status() == {"pending": 0, "ready": 3}
    with psycopg.connect(URL, dbname=dbname, autocommit=True) as conn:
        assert box.flush(conn) == 3
        allocate(conn, h)
        assert report(conn, "lab", scenario=h.scenario)[0]["net_usd"] == Decimal("0.009")


def test_exact_hit_without_any_paid_calls(db):
    events, h = scenario()
    exact = Event.model_validate(events[0].model_dump() | {"attempts": (), "cache": "exact"})
    add(db, [exact], costs(h.scenario))
    (row,) = report(db, "lab", scenario=h.scenario)
    assert row["hits"] == 1 and row["known_calls_usd"] == 0
    assert row["cache_credit_usd"] == row["net_usd"] == Decimal("0.01")
    assert report(db, "lab", models=True, scenario=h.scenario) == []


@pytest.mark.anyio
async def test_stream_retry_from_http_through_outbox_to_analytics(dbname, tmp_path):
    import httpx

    from costs.ledger import Book, Card
    from gateway.limits import Limits
    from stream_lab.fixtures import RATE, response, transcript
    from stream_lab.replay import PATH, body, session

    rates = Book(
        [
            Card(
                provider="openai",
                model="fixture-v1",
                version="synthetic",
                start=datetime.fromisoformat("2000-01-01T00:00:00+00:00"),
                end=datetime.fromisoformat("2100-01-01T00:00:00+00:00"),
                input="2",
                read="0.5",
                output="8",
            )
        ]
    )
    script = iter(
        [
            httpx.Response(429, json=RATE, headers={"retry-after": "0"}),
            response(transcript("openai")),
        ]
    )
    box = Outbox(tmp_path / "events.db", create=True)
    async with session(lambda _: next(script), box, Limits(attempts=2), rates) as http:
        result = await http.post(PATH, json=body("openai"))
    assert result.status_code == 200 and "[DONE]" in result.text
    with psycopg.connect(URL, dbname=dbname, autocommit=True) as conn:
        assert box.flush(conn) == 1 and box.flush(conn) == 0
        (row,) = report(conn, "lab", scenario="live")
        assert row["requests"] == row["retries"] == 1
        assert row["missing_usage"] == row["unknown_calls"] == 1
        assert row["known_calls_usd"] == Decimal("0.000066")
        assert row["total_usd"] is row["net_usd"] is None
        (model,) = report(conn, "lab", scenario="live", models=True)
        assert model["attempts"] == 2 and model["unsuccessful"] == 1

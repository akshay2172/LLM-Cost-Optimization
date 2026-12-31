"""Single trusted ingestion worker. The HTTP process never opens this connection."""

import hashlib
from decimal import Decimal
from pathlib import Path

from psycopg.rows import dict_row

from .ledger import Card, Event, Overhead

DDL = Path(__file__).with_name("sql") / "001_ledger.sql"


class Conflict(ValueError):
    """The same identity arrived with different accounting data."""


def initialize(conn):
    sql = DDL.read_text(encoding="utf-8").encode("utf-8")
    digest = hashlib.sha256(sql).hexdigest()
    with conn.transaction():
        if conn.execute("SELECT to_regnamespace('gateway_cost')").fetchone()[0]:
            if not conn.execute("SELECT to_regclass('gateway_cost.installation')").fetchone()[0]:
                raise Conflict("Existing schema is unmanaged. Choose a clean database.")
            if conn.execute("SELECT checksum FROM gateway_cost.installation").fetchall() != [
                (digest,)
            ]:
                raise Conflict("Existing schema requires a migration")
            return
        conn.execute(sql.decode("utf-8"))
        conn.execute("CREATE TABLE gateway_cost.installation (checksum text PRIMARY KEY)")
        conn.execute("INSERT INTO gateway_cost.installation VALUES (%s)", (digest,))


def register(conn, card: Card):
    values = (
        card.provider,
        card.model,
        card.start,
        card.end,
        card.input,
        card.output,
        card.read,
        card.write,
    )

    def known():
        row = conn.execute(
            """SELECT provider,model,starts_at,ends_at,input_per_m,output_per_m,read_per_m,write_per_m
               FROM gateway_cost.rate_cards WHERE version=%s""",
            (card.version,),
        ).fetchone()
        if row is not None and row != values:
            raise Conflict("Card version is already in use with other rates")
        return row is not None

    if known():
        return
    # Rare path. Serialize registration and check again under READ COMMITTED.
    conn.execute("LOCK TABLE gateway_cost.rate_cards IN SHARE ROW EXCLUSIVE MODE")
    if known():
        return
    if conn.execute(
        """SELECT 1 FROM gateway_cost.rate_cards
           WHERE provider=%s AND model=%s AND starts_at < %s AND ends_at > %s""",
        (card.provider, card.model, card.end, card.start),
    ).fetchone():
        raise Conflict("Overlapping tariff. Use a separate database for alternative price books.")
    conn.execute(
        "INSERT INTO gateway_cost.rate_cards VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (card.version, *values),
    )


def ingest(conn, event: Event):
    key = (event.tenant, event.request_id)
    digest = hashlib.sha256(event.model_dump_json().encode()).digest()
    with conn.transaction():
        inserted = conn.execute(
            """INSERT INTO gateway_cost.requests
               (tenant_id, request_id, app_id, scenario, started_at, status, cache_status,
                baseline_method, elapsed_ms, baseline_correct, correct, event_digest)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT DO NOTHING RETURNING 1""",
            (
                *key,
                event.app,
                event.scenario,
                event.started,
                event.status,
                event.cache,
                event.method,
                event.elapsed_ms,
                event.baseline_correct,
                event.correct,
                digest,
            ),
        ).fetchone()
        if not inserted:
            previous = conn.execute(
                "SELECT event_digest FROM gateway_cost.requests WHERE tenant_id=%s AND request_id=%s",
                key,
            ).fetchone()
            if previous != (digest,):
                raise Conflict("A different event already uses this request ID")
            return False
        cards = {line.card for _, _, line in event.lines() if line.card}
        for card in sorted(cards, key=lambda c: c.version):
            register(conn, card)
        rows = []
        for purpose, ordinal, line in event.lines():
            t = line.usage
            counts = (t.input, t.output, t.read, t.write) if t else (None,) * 4
            rows.append(
                (
                    *key,
                    purpose,
                    ordinal,
                    line.operation,
                    line.provider,
                    line.model,
                    line.outcome,
                    line.source,
                    *counts,
                    line.duration_ms,
                    line.card.version if line.card else None,
                    line.basis,
                    line.usd,
                )
            )
        if rows:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO gateway_cost.cost_lines
                       (tenant_id,request_id,purpose,ordinal,operation,provider,model,outcome,
                        usage_source,input_tokens,output_tokens,read_tokens,write_tokens,
                        duration_ms,card_version,basis,usd)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    rows,
                )
    return True


def allocate(conn, entry: Overhead):
    key = (entry.tenant, entry.scenario, entry.day)
    values = (entry.cache_usd, entry.compute_usd, entry.logging_usd, entry.basis)
    with conn.transaction():
        if conn.execute(
            """INSERT INTO gateway_cost.overhead
               (tenant_id,scenario,day,cache_usd,compute_usd,logging_usd,basis)
               VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING 1""",
            (*key, *values),
        ).fetchone():
            return True
        old = conn.execute(
            """SELECT cache_usd,compute_usd,logging_usd,basis FROM gateway_cost.overhead
               WHERE tenant_id=%s AND scenario=%s AND day=%s""",
            key,
        ).fetchone()
        if old != values:
            raise Conflict("Overhead has already been allocated for this group")
        return False


def report(conn, tenant, *, models=False, scenario=None, day=None):
    sql = "SELECT * FROM gateway_cost.by_model" if models else "SELECT * FROM gateway_cost.daily"
    sql += " WHERE tenant_id=%s"
    params = [tenant]
    if scenario is not None:
        sql += " AND scenario=%s"
        params.append(scenario)
    if day is not None:
        sql += " AND day=%s"
        params.append(day)
    sql += " ORDER BY day,scenario"
    if models:
        sql += ",operation,provider,model,card_version"
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(sql, params).fetchall()
    # PostgreSQL sums of bigint counts arrive as Decimal. Keep JSON count types stable.
    for row in rows:
        for key, value in row.items():
            if isinstance(value, Decimal) and not key.endswith("_usd"):
                row[key] = int(value)
    return rows

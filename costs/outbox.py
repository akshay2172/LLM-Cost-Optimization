"""Durable handoff for one gateway host. No chat text or provider payloads enter SQLite."""

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .ledger import Event


class Outbox:
    def __init__(self, path, *, create=False):
        self.path = Path(path).expanduser().resolve()
        if create:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            with self.connect() as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS queue (
                        request_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, app TEXT NOT NULL,
                        started TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
                        payload TEXT
                    )
                """)
        elif not self.path.is_file():
            raise FileNotFoundError("No outbox at the configured path")

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            yield db

    def reserve(self, request_id, tenant, app, started, provider, model):
        with self.connect() as db:
            db.execute(
                """INSERT INTO queue(request_id,tenant,app,started,provider,model)
                   VALUES (?,?,?,?,?,?)""",
                (str(request_id), tenant, app, started.isoformat(), provider, model),
            )

    def discard_undispatched(self, request_id, tenant, app, started):
        """Only for cancellation inside preflight, before any upstream dispatch."""
        with self.connect() as db:
            db.execute(
                """DELETE FROM queue WHERE request_id=? AND tenant=? AND app=?
                   AND started=? AND payload IS NULL""",
                (str(request_id), tenant, app, started.isoformat()),
            )

    def finish(self, event):
        with self.connect() as db:
            changed = db.execute(
                """UPDATE queue SET payload=?
                   WHERE request_id=? AND tenant=? AND app=? AND started=? AND payload IS NULL""",
                (
                    event.model_dump_json(),
                    str(event.request_id),
                    event.tenant,
                    event.app,
                    event.started.isoformat(),
                ),
            ).rowcount
            if changed != 1:
                raise RuntimeError("Missing or already completed reservation")

    def status(self):
        with self.connect() as db:
            waiting, ready = db.execute(
                "SELECT count(*)-count(payload),count(payload) FROM queue"
            ).fetchone()
            return {"pending": waiting, "ready": ready}

    def batch(self, limit):
        if not 1 <= limit <= 5000:
            raise ValueError("Choose a batch size from 1 to 5000")
        with self.connect() as db:
            return [
                Event.model_validate_json(row[0])
                for row in db.execute(
                    "SELECT payload FROM queue WHERE payload IS NOT NULL ORDER BY rowid LIMIT ?",
                    (limit,),
                )
            ]

    def flush(self, conn, limit=500):
        from psycopg.pq import TransactionStatus

        from .postgres import ingest

        if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
            raise ValueError("Need an idle autocommit connection for commit before acknowledgement")
        events = self.batch(limit)
        if not events:
            return 0
        # Any failure rolls the entire batch back. A crash between commits causes safe redelivery.
        with conn.transaction():
            for event in events:
                ingest(conn, event)
        with self.connect() as db:
            db.executemany(
                "DELETE FROM queue WHERE request_id=? AND payload IS NOT NULL",
                [(str(e.request_id),) for e in events],
            )
        return len(events)

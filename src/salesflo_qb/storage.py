from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .domain import DataError, Invoice, SourceInvoice, canonical_json, digest


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


ALLOWED_TRANSITIONS = {
    "fetched": {"needs_mapping", "needs_review", "ready", "failed"},
    "needs_mapping": {"needs_review", "ready", "failed"},
    "needs_review": {"needs_mapping", "ready", "failed"},
    "ready": {"needs_mapping", "needs_review", "posting", "failed"},
    "posting": {"imported", "failed", "outcome_unknown"},
    "outcome_unknown": {"imported", "needs_review"},
    "failed": {"needs_mapping", "needs_review", "ready"},
    "imported": {"source_changed"},
    "source_changed": {"needs_review"},
}


class Store:
    """Versioned local SQLite store. One process holds the OS lock until close."""

    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        new_directory = not self.path.parent.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if new_directory and os.name != "nt":
            os.chmod(self.path.parent, 0o700)
        self.lock = open(str(self.path) + ".lock", "a+b")
        self.db = None
        try:
            if os.name == "nt":
                import msvcrt
                self.lock.seek(0, 2)
                if self.lock.tell() == 0:
                    self.lock.write(b"0")
                    self.lock.flush()
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.lock.close()
            raise DataError("Another app instance is using this database") from exc
        try:
            self.db = sqlite3.connect(self.path)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            self._migrate()
            if os.name != "nt":
                os.chmod(self.path, 0o600)
        except Exception:
            self.close()
            raise

    def _migrate(self):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > 1:
            raise DataError("Database schema is newer than this application")
        if version == 0:
            self.db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE source_invoices (
                    key TEXT PRIMARY KEY, origin TEXT NOT NULL, distributor TEXT NOT NULL,
                    source_id TEXT NOT NULL, payload TEXT NOT NULL, canonical_hash TEXT NOT NULL,
                    fetched_at TEXT NOT NULL, UNIQUE(origin, distributor, source_id));
                CREATE TABLE source_lines (
                    invoice_key TEXT NOT NULL REFERENCES source_invoices(key), ordinal INTEGER NOT NULL,
                    payload TEXT NOT NULL, PRIMARY KEY(invoice_key, ordinal));
                CREATE TABLE raw_responses (
                    invoice_key TEXT NOT NULL REFERENCES source_invoices(key), kind TEXT NOT NULL,
                    hash TEXT NOT NULL, content TEXT NOT NULL, fetched_at TEXT NOT NULL,
                    PRIMARY KEY(invoice_key, kind, hash));
                CREATE TABLE mappings (
                    company TEXT NOT NULL, origin TEXT NOT NULL, distributor TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('customer','item')), source_code TEXT NOT NULL,
                    list_id TEXT NOT NULL, unit_conversion TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(company, origin, distributor, kind, source_code));
                CREATE TABLE sync_states (
                    company TEXT NOT NULL, invoice_key TEXT NOT NULL REFERENCES source_invoices(key),
                    state TEXT NOT NULL, source_hash TEXT NOT NULL, txn_id TEXT, edit_sequence TEXT,
                    mapping_versions TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL,
                    PRIMARY KEY(company, invoice_key));
                CREATE TABLE sync_attempts (
                    id INTEGER PRIMARY KEY, company TEXT NOT NULL, invoice_key TEXT NOT NULL,
                    state TEXT NOT NULL, created_at TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE TABLE sync_runs (
                    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
                    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
                CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
                INSERT INTO schema_version VALUES (1, strftime('%Y-%m-%dT%H:%M:%SZ','now'));
                PRAGMA user_version=1;
                COMMIT;
            """)

    def close(self):
        if self.db is not None:
            self.db.close()
        self.lock.close()  # OS releases lock on crash as well; no stale lock deletion needed.

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def save(self, invoice: Invoice, *, list_raw: str | None = None, detail_raw: str | None = None):
        key = invoice.source.key
        payload = canonical_json(invoice.to_dict())
        with self.db:
            self.db.execute("""INSERT INTO source_invoices VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(key) DO UPDATE SET payload=excluded.payload,
                    canonical_hash=excluded.canonical_hash, fetched_at=excluded.fetched_at""",
                (key, invoice.source.origin, invoice.source.distributor, invoice.source.source_id,
                 payload, invoice.canonical_hash, now()))
            self.db.execute("DELETE FROM source_lines WHERE invoice_key=?", (key,))
            if invoice.details:
                for i, line in enumerate(invoice.to_dict()["details"]["lines"]):
                    self.db.execute("INSERT INTO source_lines VALUES (?,?,?)", (key, i, canonical_json(line)))
            for kind, raw in (("list", list_raw), ("detail", detail_raw)):
                if raw is not None:
                    self.db.execute("INSERT OR IGNORE INTO raw_responses VALUES (?,?,?,?,?)", (key, kind, digest(raw), raw, now()))
            self.db.execute("""UPDATE sync_states SET state='source_changed',updated_at=?
                WHERE invoice_key=? AND state='imported' AND source_hash<>?""", (now(), key, invoice.canonical_hash))

    def discover(self, source: SourceInvoice, raw: str):
        old = self.get(source.key)
        # Repeated discovery must not discard unchanged parsed details.
        from dataclasses import asdict
        details = old.details if old and asdict(old.source) == asdict(source) else None
        self.save(Invoice(source, details), list_raw=raw)

    def get(self, key: str) -> Invoice | None:
        row = self.db.execute("SELECT payload FROM source_invoices WHERE key=?", (key,)).fetchone()
        return Invoice.from_dict(json.loads(row[0])) if row else None

    def invoices(self) -> list[Invoice]:
        return [Invoice.from_dict(json.loads(r[0])) for r in self.db.execute("SELECT payload FROM source_invoices ORDER BY source_id")]

    def mapping(self, company: str, invoice: Invoice, kind: str, code: str):
        return self.db.execute("""SELECT * FROM mappings
            WHERE company=? AND origin=? AND distributor=? AND kind=? AND source_code=?""",
            (company, invoice.source.origin, invoice.source.distributor, kind, code)).fetchone()

    def state(self, company: str, key: str):
        return self.db.execute("SELECT * FROM sync_states WHERE company=? AND invoice_key=?", (company, key)).fetchone()

    def check_output_path(self, path: Path):
        protected = {str(self.path) + suffix for suffix in ("", ".lock", "-wal", "-shm", "-journal")}
        resolved = str(path.resolve())
        if os.path.normcase(resolved) in {os.path.normcase(p) for p in protected}:
            raise DataError("Export path cannot overwrite the application database or its sidecar files")

    def transition(self, company: str, invoice: Invoice, state: str, *, txn_id=None, edit_sequence=None, mapping_versions=None):
        if not company.strip():
            raise DataError("Company identity is required")
        current = self.state(company, invoice.source.key)
        previous = current["state"] if current else "fetched"
        if state != previous and state not in ALLOWED_TRANSITIONS[previous]:
            raise DataError(f"Invalid sync transition: {previous} -> {state}")
        if state == "imported" and (not txn_id or not edit_sequence):
            raise DataError("Confirmed TxnID and EditSequence required")
        with self.db:
            self.db.execute("""INSERT INTO sync_states VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(company,invoice_key) DO UPDATE SET state=excluded.state,
                  source_hash=excluded.source_hash,txn_id=COALESCE(excluded.txn_id,sync_states.txn_id),
                  edit_sequence=COALESCE(excluded.edit_sequence,sync_states.edit_sequence),
                  mapping_versions=excluded.mapping_versions,updated_at=excluded.updated_at""",
                (company, invoice.source.key, state, invoice.canonical_hash, txn_id, edit_sequence,
                 canonical_json(mapping_versions or {}), now()))
            self.db.execute("INSERT INTO sync_attempts(company,invoice_key,state,created_at,detail) VALUES (?,?,?,?,?)",
                            (company, invoice.source.key, state, now(), previous + " -> " + state))

    @contextmanager
    def run(self):
        with self.db:
            # A prior process may have died before recording run completion.
            self.db.execute("UPDATE sync_runs SET status='incomplete',finished_at=?,detail='Process ended before completion' WHERE status='running'", (now(),))
            run_id = self.db.execute("INSERT INTO sync_runs(started_at,status) VALUES (?,'running')", (now(),)).lastrowid
        try:
            yield run_id
        except BaseException:
            with self.db:
                self.db.execute("UPDATE sync_runs SET status='incomplete',finished_at=?,detail=? WHERE id=?",
                                (now(), "Collection stopped; review raw responses and rerun", run_id))
            raise
        else:
            with self.db:
                self.db.execute("UPDATE sync_runs SET status='complete',finished_at=? WHERE id=?", (now(), run_id))

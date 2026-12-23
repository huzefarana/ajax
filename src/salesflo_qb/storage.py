from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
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

    def __init__(self, path: str | Path, *, business_id='legacy'):
        if not isinstance(business_id, str) or not business_id.strip():
            raise DataError('Business identity is required')
        self.business_id = business_id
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
        if version > 2:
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
        if version < 2:
            self._business_migration()

    def _business_migration(self):
        # Keep a SQLite-consistent recovery copy before upgrading existing data.
        if any(self.db.execute('SELECT COUNT(*) FROM ' + name).fetchone()[0]
               for name in ('source_invoices', 'mappings', 'sync_runs')):
            backup_path = self.path.with_name(self.path.name + '.before-businesses.bak')
            if not backup_path.exists():
                temporary = backup_path.with_suffix(backup_path.suffix + '.tmp')
                with closing(sqlite3.connect(temporary)) as backup:
                    self.db.backup(backup)
                temporary.replace(backup_path)
        tables = ('source_invoices', 'source_lines', 'raw_responses', 'mappings',
                  'sync_states', 'sync_attempts', 'sync_runs')
        schemas = {table: self.db.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()[0]
                   for table in tables}
        self.db.execute('PRAGMA foreign_keys=OFF')
        try:
            self.db.execute('BEGIN IMMEDIATE')
            for table in tables:
                schema = schemas[table]
                # New composite keys allow the same source identifier in different businesses.
                schema = schema.replace('key TEXT PRIMARY KEY', 'key TEXT NOT NULL')
                schema = schema.replace('REFERENCES source_invoices(key)', '')
                schema = schema.replace('UNIQUE(origin, distributor, source_id)',
                    'PRIMARY KEY(business_id,key), UNIQUE(business_id,origin, distributor, source_id)')
                for fields in ('invoice_key, ordinal', 'invoice_key, kind, hash',
                               'company, origin, distributor, kind, source_code', 'company, invoice_key'):
                    schema = schema.replace('PRIMARY KEY(' + fields + ')', 'PRIMARY KEY(business_id,' + fields + ')')
                constraint = re.search(r',\s*(?:PRIMARY KEY|UNIQUE|FOREIGN KEY)\s*\(', schema)
                index = constraint.start() if constraint else schema.rfind(')')
                schema = schema[:index] + ", business_id TEXT NOT NULL DEFAULT 'legacy'" + schema[index:]
                suffix = ''
                if table in ('source_lines', 'raw_responses', 'sync_states'):
                    suffix += ', FOREIGN KEY(business_id,invoice_key) REFERENCES source_invoices(business_id,key)'
                schema = schema[:schema.rfind(')')] + suffix + ')'
                self.db.execute('ALTER TABLE ' + table + ' RENAME TO old_' + table)
                self.db.execute(schema)
                columns = ','.join(r[1] for r in self.db.execute('PRAGMA table_info(old_' + table + ')'))
                self.db.execute(f'INSERT INTO {table} ({columns}) SELECT {columns} FROM old_{table}')
                self.db.execute('DROP TABLE old_' + table)
            self.db.execute('''CREATE TABLE businesses (
                business_id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                origin TEXT NOT NULL, company_file TEXT NOT NULL DEFAULT '',
                config_file TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
            self.db.execute('INSERT INTO schema_version VALUES (2,?)', (now(),))
            if self.db.execute('PRAGMA foreign_key_check').fetchone():
                raise DataError('Business migration failed relationship verification')
            self.db.execute('PRAGMA user_version=2')
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self.db.execute('PRAGMA foreign_keys=ON')

    def cash_customer(self, company):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cash_settings'").fetchone():
            return None
        row = self.db.execute('SELECT customer FROM cash_settings WHERE business_id=? AND company=?',
                              (self.business_id, company)).fetchone()
        return row[0] if row else None

    def set_cash_customer(self, company, customer):
        with self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS cash_settings (
                business_id TEXT, company TEXT, customer TEXT, PRIMARY KEY(business_id,company))''')
            self.db.execute('INSERT OR REPLACE INTO cash_settings VALUES (?,?,?)',
                            (self.business_id, company, customer))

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
            self.db.execute("""INSERT INTO source_invoices VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(business_id,key) DO UPDATE SET payload=excluded.payload,
                    canonical_hash=excluded.canonical_hash, fetched_at=excluded.fetched_at""",
                (key, invoice.source.origin, invoice.source.distributor, invoice.source.source_id,
                 payload, invoice.canonical_hash, now(), self.business_id))
            self.db.execute("DELETE FROM source_lines WHERE invoice_key=? AND business_id=?", (key, self.business_id))
            if invoice.details:
                for i, line in enumerate(invoice.to_dict()["details"]["lines"]):
                    self.db.execute("INSERT INTO source_lines VALUES (?,?,?,?)", (key, i, canonical_json(line), self.business_id))
            for kind, raw in (("list", list_raw), ("detail", detail_raw)):
                if raw is not None:
                    self.db.execute("INSERT OR IGNORE INTO raw_responses VALUES (?,?,?,?,?,?)", (key, kind, digest(raw), raw, now(), self.business_id))
            self.db.execute("""UPDATE sync_states SET state='source_changed',updated_at=?
                WHERE invoice_key=? AND business_id=? AND state='imported' AND source_hash<>?""", (now(), key, self.business_id, invoice.canonical_hash))

    def discover(self, source: SourceInvoice, raw: str):
        old = self.get(source.key)
        # Repeated discovery must not discard unchanged parsed details.
        from dataclasses import asdict
        details = old.details if old and asdict(old.source) == asdict(source) else None
        self.save(Invoice(source, details), list_raw=raw)

    def get(self, key: str) -> Invoice | None:
        row = self.db.execute("SELECT payload FROM source_invoices WHERE key=? AND business_id=?", (key, self.business_id)).fetchone()
        return Invoice.from_dict(json.loads(row[0])) if row else None

    def invoices(self) -> list[Invoice]:
        return [Invoice.from_dict(json.loads(r[0])) for r in self.db.execute("SELECT payload FROM source_invoices WHERE business_id=? ORDER BY source_id", (self.business_id,))]

    def mapping(self, company: str, invoice: Invoice, kind: str, code: str):
        return self.db.execute("""SELECT * FROM mappings
            WHERE company=? AND origin=? AND distributor=? AND kind=? AND source_code=? AND business_id=?""",
            (company, invoice.source.origin, invoice.source.distributor, kind, code, self.business_id)).fetchone()

    def state(self, company: str, key: str):
        return self.db.execute("SELECT * FROM sync_states WHERE company=? AND invoice_key=? AND business_id=?", (company, key, self.business_id)).fetchone()

    def save_mapping(self, company, origin, distributor, kind, code, list_id, unit_conversion=''):
        self.db.execute('''INSERT INTO mappings VALUES (?,?,?,?,?,?,?,1,?,?)
            ON CONFLICT(business_id,company,origin,distributor,kind,source_code) DO UPDATE SET
            list_id=excluded.list_id,unit_conversion=excluded.unit_conversion,
            version=mappings.version+1,updated_at=excluded.updated_at
            WHERE mappings.list_id<>excluded.list_id OR mappings.unit_conversion<>excluded.unit_conversion''',
            (company, origin, distributor, kind, code, list_id, unit_conversion, now(), self.business_id))

    def check_output_path(self, path: Path):
        protected = {str(self.path) + suffix for suffix in ("", ".lock", "-wal", "-shm", "-journal")}
        resolved = str(path.resolve())
        if os.path.normcase(resolved) in {os.path.normcase(p) for p in protected}:
            raise DataError("Export path cannot overwrite the application database or its sidecar files")

    def transition(self, company: str, invoice: Invoice, state: str, *, txn_id=None, edit_sequence=None, mapping_versions=None, members=()):
        with self.db:
            self._transition(company, invoice, state, txn_id, edit_sequence, mapping_versions)
            for member in members:
                self._transition(company, member, state, txn_id, edit_sequence, {'cash_group': invoice.source.key})

    def _transition(self, company, invoice, state, txn_id, edit_sequence, mapping_versions):
        if not company.strip():
            raise DataError("Company identity is required")
        current = self.state(company, invoice.source.key)
        previous = current["state"] if current else "fetched"
        if state != previous and state not in ALLOWED_TRANSITIONS[previous]:
            raise DataError(f"Invalid sync transition: {previous} -> {state}")
        if state == "imported" and (not txn_id or not edit_sequence):
            raise DataError("Confirmed TxnID and EditSequence required")
        self.db.execute("""INSERT INTO sync_states VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(business_id,company,invoice_key) DO UPDATE SET state=excluded.state,
              source_hash=excluded.source_hash,txn_id=COALESCE(excluded.txn_id,sync_states.txn_id),
              edit_sequence=COALESCE(excluded.edit_sequence,sync_states.edit_sequence),
              mapping_versions=excluded.mapping_versions,updated_at=excluded.updated_at""",
            (company, invoice.source.key, state, invoice.canonical_hash, txn_id, edit_sequence,
             canonical_json(mapping_versions or {}), now(), self.business_id))
        self.db.execute("INSERT INTO sync_attempts(company,invoice_key,state,created_at,detail,business_id) VALUES (?,?,?,?,?,?)",
                        (company, invoice.source.key, state, now(), previous + " -> " + state, self.business_id))

    @contextmanager
    def run(self):
        with self.db:
            # A prior process may have died before recording run completion.
            self.db.execute("UPDATE sync_runs SET status='incomplete',finished_at=?,detail='Process ended before completion' WHERE status='running' AND business_id=?", (now(), self.business_id))
            run_id = self.db.execute("INSERT INTO sync_runs(started_at,status,business_id) VALUES (?,'running',?)", (now(), self.business_id)).lastrowid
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

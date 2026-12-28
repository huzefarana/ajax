import copy
import csv
import json

import pytest

from salesflo_qb.domain import DataError, Invoice
from salesflo_qb.mappings import FIELDS, csv_restore, csv_safe, export_mappings, import_mappings
from salesflo_qb.quickbooks.fake import FakeAdapter
from salesflo_qb.storage import Store
from salesflo_qb.sync import export_report, preview, simulate_post


def test_idempotency_precision_hashes_and_raw_history(store, invoice, list_text, detail_text):
    for _ in range(2):
        store.save(invoice, list_raw=list_text, detail_raw=detail_text)
    stored = store.get(invoice.source.key)
    assert stored.to_dict() == invoice.to_dict()
    assert stored.source.amount_raw == "2792.5922695883"
    assert stored.details.lines[2].total_raw == "857.65857628972"
    assert store.db.execute("SELECT COUNT(*) FROM source_invoices").fetchone()[0] == 1
    assert store.db.execute("SELECT COUNT(*) FROM source_lines").fetchone()[0] == 4
    assert store.db.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0] == 2
    store.discover(invoice.source, list_text)
    assert store.get(invoice.source.key).canonical_hash == invoice.canonical_hash
    store.save(invoice, detail_raw=detail_text + "\n")
    assert store.get(invoice.source.key).canonical_hash == invoice.canonical_hash
    assert store.db.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0] == 3


def test_source_change_scoped_to_imported_company(store, invoice):
    store.save(invoice)
    simulate_post(store, invoice, FakeAdapter("one"))
    old_hash = invoice.canonical_hash
    changed = copy.deepcopy(invoice)
    changed.source.amount_raw = "3000.000000001"
    store.save(changed)
    state = store.state("FAKE:one", invoice.source.key)
    assert state["state"] == "source_changed"
    assert state["source_hash"] == old_hash
    assert store.state("FAKE:two", invoice.source.key) is None
    with pytest.raises(DataError):
        simulate_post(store, changed, FakeAdapter("one"))


def test_one_source_bill_one_record_even_same_customer_day(store, invoice):
    store.save(invoice)
    other = copy.deepcopy(invoice)
    other.source.source_id = "9000002"
    other.source.invoice_number = "DEMO-INV-002"
    store.save(other)
    assert len(store.invoices()) == 2
    # Same ID in another distributor is also a distinct source identity.
    other.source.distributor = "Other Distributor"
    store.save(other)
    assert len(store.invoices()) == 3


def test_writer_lock_and_release(store):
    with pytest.raises(DataError, match="Another app instance"):
        Store(store.path)


def test_future_schema_is_rejected(tmp_path):
    import sqlite3
    path = tmp_path / "future.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=99")
    with pytest.raises(DataError, match="newer"):
        Store(path)


def test_transition_gates_and_missing_success_identifiers(store, invoice):
    store.save(invoice)
    with pytest.raises(DataError, match="transition"):
        store.transition("one", invoice, "imported", txn_id="x", edit_sequence="y")
    store.transition("one", invoice, "ready")
    store.transition("one", invoice, "posting")
    with pytest.raises(DataError, match="TxnID"):
        store.transition("one", invoice, "imported")


def write_mappings(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_explicit_mappings_are_company_scoped_and_versioned(store, invoice, tmp_path):
    store.save(invoice)
    path = tmp_path / "mapping.csv"
    assert export_mappings(store, "company-A", path) == 5
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    with pytest.raises(DataError, match="ListID"):
        import_mappings(store, "company-A", path)
    for n, row in enumerate(rows):
        row["list_id"] = f"VERIFIED-LIST-ID-{n}"
    write_mappings(path, rows)
    import_mappings(store, "company-A", path)
    import_mappings(store, "company-A", path)
    assert store.mapping("company-A", invoice, "customer", invoice.source.customer_code)["version"] == 1
    assert store.mapping("company-B", invoice, "customer", invoice.source.customer_code) is None
    assert preview(store, "company-A")["invoices"][0]["review_state"] == "needs_review"
    assert preview(store, "company-B")["invoices"][0]["review_state"] == "needs_mapping"
    rows[0]["list_id"] = "VERIFIED-CHANGED-ID"
    write_mappings(path, rows)
    import_mappings(store, "company-A", path)
    assert store.mapping("company-A", invoice, rows[0]["kind"], rows[0]["source_code"])["version"] == 2
    with pytest.raises(DataError, match="another company"):
        import_mappings(store, "company-B", path)


def test_mapping_import_atomic_on_bad_last_row(store, invoice, tmp_path):
    store.save(invoice)
    path = tmp_path / "mapping.csv"
    export_mappings(store, "one", path)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        row["list_id"] = "EXPLICIT-ID"
    rows[-1]["unit_conversion"] = "NaN"
    write_mappings(path, rows)
    with pytest.raises(DataError):
        import_mappings(store, "one", path)
    assert store.db.execute("SELECT COUNT(*) FROM mappings").fetchone()[0] == 0


@pytest.mark.parametrize("value", ["=SUM(1,2)", " +1", "-1", "@formula", "\tformula", "\nformula", "'literal", "normal"])
def test_csv_formula_safety_and_roundtrip(value):
    assert csv_restore(csv_safe(value)) == value
    if value != "normal":
        assert csv_safe(value).startswith("'")


def test_mapping_roundtrip_preserves_formula_like_ids(store, invoice, tmp_path):
    invoice.source.customer_code = "=DANGEROUS()"
    store.save(invoice)
    path = tmp_path / "mapping.csv"
    export_mappings(store, "one", path)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert any(r["source_code"] == "'=DANGEROUS()" for r in rows)
    for row in rows:
        row["list_id"] = "ID"
    write_mappings(path, rows)
    import_mappings(store, "one", path)
    assert store.mapping("one", invoice, "customer", "=DANGEROUS()")


def test_reports_preserve_source_dates_amounts_and_formula_safety(store, invoice, tmp_path):
    invoice.source.customer_name = "=COMMAND()"
    store.save(invoice)
    report = preview(store, "one")
    assert report["result"] == "NOT IMPORTED"
    assert not report["invoices"][0]["real_post_ready"]
    for format in ("json", "csv"):
        path = tmp_path / ("report." + format)
        export_report(report, path, format)
        text = path.read_text(encoding="utf-8-sig")
        assert "2792.5922695883" in text
        assert "2792.60" in text
        assert "NOT IMPORTED" in text
        if format == "csv":
            with path.open(encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            assert row["customer_name"] == "'=COMMAND()"


def test_reporting_dates_explicit_and_late_entries_not_excluded(store, invoice):
    store.save(invoice)
    with pytest.raises(DataError, match="explicit"):
        preview(store, "one", date_basis="unspecified", start="2026-11-13")
    invoice.source.settlement_date = '2026-11-14'
    store.save(invoice)
    assert not preview(store, "one", end="2026-11-13")["invoices"]
    assert len(preview(store, "one", start="2026-11-14")["invoices"]) == 1
    assert len(preview(store, "one", date_basis="created", start="2026-11-13")["invoices"]) == 1
    assert len(preview(store, "one", date_basis="business", start="2026-11-13")["invoices"]) == 0
    with pytest.raises(DataError):
        preview(store, "one", date_basis="created", start="bad")
    with pytest.raises(DataError):
        preview(store, "one", date_basis="created", start="2026-11-14", end="2026-11-13")


def test_exports_cannot_overwrite_database_or_sidecars(store, invoice):
    store.save(invoice)
    for suffix in ("", ".lock", "-wal", "-shm", "-journal"):
        from pathlib import Path
        with pytest.raises(DataError, match="overwrite"):
            export_mappings(store, "one", Path(str(store.path) + suffix))
    assert store.get(invoice.source.key)


def test_report_includes_latest_incomplete_collection(store, invoice):
    store.save(invoice)
    with pytest.raises(DataError):
        with store.run():
            raise DataError("Stopped collection")
    report = preview(store, "one")
    assert report["latest_collection"]["status"] == "incomplete"
    assert not report["collection_complete"]

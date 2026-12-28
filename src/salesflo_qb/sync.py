"""Review reports and a fake-only recovery exercise. No production sync command."""

import csv
import json
from pathlib import Path

from .domain import DataError, Issue, normalize
from .mappings import csv_safe
from .quickbooks.base import OutcomeUnknown, WriteFailed
from .storage import now
from .validation import validate


def preview(store, company: str, *, date_basis="settlement", start=None, end=None):
    from datetime import datetime
    if date_basis not in ("unspecified", "business", "created", "settlement"):
        raise DataError("Invalid reporting date basis")
    if (start or end) and date_basis == "unspecified":
        raise DataError("Date filters require an explicit --date-basis")
    try:
        low = datetime.strptime(start, "%Y-%m-%d").date() if start else None
        high = datetime.strptime(end, "%Y-%m-%d").date() if end else None
    except ValueError:
        raise DataError("Date filters must use YYYY-MM-DD") from None
    if low and high and low > high:
        raise DataError("Start date is after end date")
    results = []
    for invoice in store.invoices():
        issues = validate(invoice)
        source = invoice.source
        if date_basis == 'settlement' and not source.settlement_date and (low or high):
            continue
        if low or high:
            raw = source.business_date if date_basis == "business" else source.created_at
            pattern = "%d %b %Y" if date_basis == "business" else "%d %b %Y %I:%M:%S %p"
            if date_basis == 'settlement':
                raw, pattern = source.settlement_date, '%Y-%m-%d'
            try:
                day = datetime.strptime(normalize(raw), pattern).date()
            except ValueError:
                # A malformed date cannot be silently excluded from a report.
                raise DataError(f"Cannot date-filter invoice {source.source_id}: invalid source date") from None
            if (low and day < low) or (high and day > high):
                continue
        codes = [("customer", source.customer_code)]
        if invoice.details:
            codes.extend(("item", line.sku) for line in invoice.details.lines)
        mappings = []
        missing = False
        for kind, code in dict.fromkeys(codes):
            mapping = store.mapping(company, invoice, kind, code)
            if not mapping:
                missing = True
                issues.append(Issue("missing_mapping", f"Explicit {kind} mapping required for {code or '(missing code)'}"))
            mappings.append({"kind": kind, "source_code": code, "list_id": mapping["list_id"] if mapping else None,
                             "version": mapping["version"] if mapping else None,
                             "unit_conversion": mapping["unit_conversion"] if mapping else None})
        state = store.state(company, source.key)
        status = "needs_mapping" if missing else "needs_review"
        if state:
            status = state["state"]
            if status in ("fetched", "needs_mapping", "needs_review", "ready", "failed"):
                status = "needs_mapping" if missing else "needs_review"
        results.append({"result": "NOT IMPORTED", "source_key": source.key, "company": company,
                        "source_hash": invoice.canonical_hash, "review_state": status,
                        "real_post_ready": False, "invoice": invoice.to_dict(), "mappings": mappings,
                        "issues": [{"code": i.code, "message": i.message} for i in issues]})
    latest = store.db.execute("SELECT * FROM sync_runs WHERE business_id=? ORDER BY id DESC LIMIT 1", (store.business_id,)).fetchone()
    collection = dict(latest) if latest else None
    return {"result": "NOT IMPORTED", "phase": 1, "generated_at": now(), "company": company,
            "latest_collection": collection,
            "collection_complete": bool(latest and latest["status"] == "complete"),
            "reporting_date_basis": date_basis, "start": start, "end": end, "invoices": results}


def export_report(report: dict, path: Path, format: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    if format == "json":
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return
    fields = ["result", "company", "source_key", "invoice_number", "customer_code", "customer_name",
              "settlement_date", "business_date", "created_at", "reporting_date_basis", "status", "list_total_raw",
              "detail_total_raw", "footer_total_raw", "review_state", "real_post_ready", "lines_json", "mappings_json", "issues_json"]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for entry in report["invoices"]:
            source, details = entry["invoice"]["source"], entry["invoice"]["details"]
            row = {"result": "NOT IMPORTED", "company": entry["company"], "source_key": entry["source_key"],
                   "invoice_number": source["invoice_number"], "customer_code": source["customer_code"],
                   "customer_name": source["customer_name"], "business_date": source["business_date"],
                   "settlement_date": source.get("settlement_date") or "",
                   "created_at": source["created_at"], "reporting_date_basis": report["reporting_date_basis"],
                   "status": source["status"], "list_total_raw": source["amount_raw"],
                   "detail_total_raw": details["metadata"].get("_total", "") if details else "",
                   "footer_total_raw": details["footer_total_raw"] if details else "",
                   "review_state": entry["review_state"], "real_post_ready": "False",
                   "lines_json": json.dumps(details["lines"] if details else [], ensure_ascii=False),
                   "mappings_json": json.dumps(entry["mappings"], ensure_ascii=False),
                   "issues_json": json.dumps(entry["issues"], ensure_ascii=False)}
            writer.writerow({k: csv_safe(str(v)) for k, v in row.items()})


def simulate_post(store, invoice, adapter):
    """Test harness ONLY: deliberately bypasses unresolved accounting gates for a fake.

    Uses a FAKE: company namespace, preventing simulations from polluting real history.
    Any future production orchestration must enforce validate() and mappings first.
    """
    from .quickbooks.fake import FakeAdapter
    if type(adapter) is not FakeAdapter:
        raise DataError("Only the in-memory fake adapter can be simulated")
    company = "FAKE:" + adapter.company_identity
    state = store.state(company, invoice.source.key)
    if state and state["state"] == "imported":
        return state["txn_id"]
    if state and state["state"] == "source_changed":
        raise DataError("Changed source needs review; no automatic updates")
    matches = adapter.reconcile(invoice.source.key)
    if len(matches) > 1:
        raise DataError("Ambiguous reconciliation; manual review required")
    uncertain = state and state["state"] in ("posting", "outcome_unknown")
    if uncertain:
        if state["state"] == "posting":
            store.transition(company, invoice, "outcome_unknown")
        if not matches:
            # Absence alone does not prove failure (target queries may be stale).
            raise DataError("Uncertain outcome has no confirmed match; review before retry")
    elif not matches:
        store.transition(company, invoice, "ready")
        store.transition(company, invoice, "posting")
        try:
            transaction = adapter.add(invoice.source.key, invoice.to_dict())
            matches = [transaction]
        except OutcomeUnknown:
            store.transition(company, invoice, "outcome_unknown")
            return None
        except WriteFailed:
            store.transition(company, invoice, "failed")
            return None
    elif not state or state["state"] not in ("posting", "outcome_unknown"):
        # A target match can predate this database (e.g. restored local backup).
        store.transition(company, invoice, "ready")
        store.transition(company, invoice, "posting")
    transaction = matches[0]
    store.transition(company, invoice, "imported", txn_id=transaction.txn_id, edit_sequence=transaction.edit_sequence)
    return transaction.txn_id

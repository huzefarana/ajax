import csv
from pathlib import Path

from .domain import DataError, decimal_value, normalize
from .storage import now


FIELDS = ["company", "origin", "distributor", "kind", "source_code", "list_id", "unit_conversion"]


def csv_safe(value: str) -> str:
    # Prefix formula-triggering strings, including those hidden behind whitespace.
    if value.startswith("'") or value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r", "\n")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def csv_restore(value: str) -> str:
    if value.startswith("'") and csv_safe(value[1:]) == value:
        return value[1:]
    return value


def export_mappings(store, company: str, path: Path):
    store.check_output_path(path)
    rows = {}
    for row in store.db.execute("SELECT * FROM mappings WHERE company=?", (company,)):
        key = (row["origin"], row["distributor"], row["kind"], row["source_code"])
        rows[key] = {f: row[f] for f in FIELDS}
    for invoice in store.invoices():
        codes = [("customer", invoice.source.customer_code)]
        if invoice.details:
            codes += [("item", line.sku) for line in invoice.details.lines if line.sku]
        for kind, code in codes:
            key = (invoice.source.origin, invoice.source.distributor, kind, code)
            rows.setdefault(key, dict(zip(FIELDS, (company, *key, "", ""))))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows({k: csv_safe(str(v)) for k, v in row.items()} for _, row in sorted(rows.items()))
    return len(rows)


def import_mappings(store, company: str, path: Path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != FIELDS:
            raise DataError("Mapping CSV columns must match the exported template exactly")
        parsed = []
        seen = set()
        for number, row in enumerate(reader, 2):
            if None in row or any(v is None for v in row.values()):
                raise DataError(f"Malformed mapping CSV row {number}")
            row = {k: csv_restore(v) for k, v in row.items()}
            if row["company"] != company:
                raise DataError(f"Mapping row {number} belongs to another company")
            if row["kind"] not in ("customer", "item") or any(not row[f].strip() for f in FIELDS[:-1]):
                raise DataError(f"Mapping row {number}: explicit identity and ListID required")
            row["distributor"] = normalize(row["distributor"])
            row["source_code"] = normalize(row["source_code"])
            if row["unit_conversion"]:
                if row["kind"] != "item" or decimal_value(row["unit_conversion"]) <= 0:
                    raise DataError(f"Mapping row {number}: invalid explicit item conversion")
            key = tuple(row[f] for f in FIELDS[:5])
            if key in seen:
                raise DataError(f"Duplicate mapping key at row {number}")
            seen.add(key)
            parsed.append(row)
    # Validate every row before changing anything; import is all-or-nothing.
    with store.db:
        for row in parsed:
            store.db.execute("""INSERT INTO mappings VALUES (?,?,?,?,?,?,?,1,?)
                ON CONFLICT(company,origin,distributor,kind,source_code) DO UPDATE SET
                  list_id=excluded.list_id,unit_conversion=excluded.unit_conversion,
                  version=mappings.version+1,updated_at=excluded.updated_at
                WHERE mappings.list_id<>excluded.list_id OR mappings.unit_conversion<>excluded.unit_conversion""",
                tuple(row[f] for f in FIELDS) + (now(),))
    return len(parsed)

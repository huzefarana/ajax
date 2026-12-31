from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime

from bs4 import BeautifulSoup

from ..domain import DataError, Details, Issue, Line, RetryableRead, SourceInvoice, decimal_value, normalize


class SessionExpired(DataError):
    pass


def check_login(text: str) -> None:
    # Login may return HTTP 200. Inspect markup, never execute source scripts.
    if len(text) < 500 and re.search(r"unauthori[sz]ed\s+access|session\s+(?:has\s+)?expired", text, re.I):
        raise SessionExpired("Salesflo session expired or unauthorized; renew it locally")
    if "<" in text:
        soup = BeautifulSoup(text, "html.parser")
        if soup.select_one('input[type="password"]') or soup.select_one('form[action*="login" i]'):
            raise SessionExpired("Salesflo session expired; renew it locally")


@dataclass
class Page:
    number: int
    total: int
    records: int
    invoices: list[SourceInvoice]


def parse_list(text: str, origin: str, *, allow_empty_filtered_page=False) -> Page:
    check_login(text)
    try:
        value = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise DataError("Invoice list is not JSON") from exc
    if not isinstance(value, dict):
        raise DataError("Invoice list must be an object")
    def count(name: str) -> int:
        raw = value.get(name)
        if isinstance(raw, bool) or not re.fullmatch(r"\d+", str(raw)):
            raise DataError(f"Invalid pagination field: {name}")
        return int(raw)
    page, total, records = count("page"), count("total"), count("records")
    rows = value.get("rows")
    if not isinstance(rows, list) or page < 1 or (total and page > total):
        raise DataError("Invalid invoice list pagination/rows")
    if ((records == 0 and rows) or (total == 0 and (rows or records))
            or (records > 0 and not rows and not allow_empty_filtered_page)):
        raise DataError("Inconsistent invoice list counts")
    invoices = []
    for row in rows:
        if not isinstance(row, dict):
            raise DataError("Malformed invoice list row")
        cells, source_id = row.get("cell"), row.get("id")
        if not isinstance(source_id, str) or not re.fullmatch(r"\d+", source_id):
            raise DataError("Missing/invalid invoice ID")
        # Columns 0-11 contain the required invoice fields through status.
        # Businesses may omit or add trailing reason/action columns.
        if not isinstance(cells, list) or len(cells) < 12:
            raise DataError(f"Invoice {source_id}: expected at least 12 required cells through Invoice Status")
        if any(not isinstance(cells[i], str) for i in range(12)) or cells[0] != source_id:
            raise DataError(f"Invoice {source_id}: malformed required cells or ID mismatch")
        if any(not normalize(cells[i]) for i in (1, 2, 5, 6)):
            raise DataError(f"Invoice {source_id}: missing identity/customer field")
        decimal_value(cells[10])
        issues = []
        for idx, pattern in ((8, "%d %b %Y"), (9, "%d %b %Y %I:%M:%S %p")):
            try:
                datetime.strptime(normalize(cells[idx]), pattern)
            except ValueError:
                issues.append(Issue("invalid_date", f"Source date field {idx} is unrecognized"))
        invoices.append(SourceInvoice(origin, normalize(cells[1]), source_id, cells[2], cells[5],
                                      normalize(cells[6]), cells[8], cells[9], cells[10], cells[11], cells, issues))
    return Page(page, total, records, invoices)


def label_key(text: str) -> str:
    return normalize(text).rstrip(":").casefold()


def parse_details(text: str) -> Details:
    check_login(text)
    soup = BeautifulSoup(text, "html.parser")
    metadata, issues = {}, []
    for label in soup.select('.FieldTitle, [id^="FieldTitle_"]'):
        key = label_key(label.get_text(" ", strip=True))
        ident = label.get("id", "")
        # Captured-layout fallback pairs matching numeric suffixes.
        value = soup.find(id=ident.replace("FieldTitle_", "FieldValue_", 1)) if ident.startswith("FieldTitle_") else None
        if value is None:
            parent = label.parent
            values = parent.select(".FieldValue") if parent else []
            value = values[0] if len(values) == 1 else None
        if value is not None and key:
            if key in metadata:
                issues.append(Issue("duplicate_metadata", f"Duplicate source label: {key}"))
            metadata[key] = value.get_text(" ", strip=True)
    required = {"invoice_number": ("invoice number", "invoice no", "invoice no.", "invoice #"),
                "customer": ("customer", "customer name", "store", "store name"),
                "total": ("total", "invoice total", "invoice total with tax", "total amount", "invoice amount")}
    for name, aliases in required.items():
        matches = [metadata[a] for a in aliases if metadata.get(a)]
        if len(matches) != 1:
            issues.append(Issue("missing_metadata", f"Required detail field missing/ambiguous: {name}"))
        else:
            metadata["_" + name] = matches[0]
    if metadata.get("_total"):
        try:
            decimal_value(metadata["_total"])
        except DataError:
            issues.append(Issue("invalid_header_total", "Detail header total is not a plain decimal"))

    candidates = []
    expected = ["units", "item price exclude tax", "item price tax", "item price with tax", "total"]
    for table in soup.find_all("table"):
        # Ignore outer layout tables containing nested item tables.
        headers = [row for row in table.find_all("tr") if row.find_parent("table") is table]
        for row in headers:
            cells = row.find_all(["td", "th"], recursive=False)
            texts = [label_key(c.get_text(" ", strip=True)) for c in cells]
            if len(texts) == 7 and texts[2:] == expected and "sku" in texts[1]:
                candidates.append((table, row))
                break
    if len(candidates) != 1:
        raise RetryableRead(f"Invoice details: expected exactly one recognized seven-column SKU table, found {len(candidates)}. Check the layout if this persists.")
    table, header = candidates[0]
    lines = []
    started = False
    for row in table.find_all("tr"):
        if row.find_parent("table") is not table:
            continue
        if row is header:
            started = True
            continue
        if not started:
            continue
        cells = row.find_all(["td", "th"], recursive=False)
        texts = [c.get_text(" ", strip=True) for c in cells]
        if not texts or row.find_parent("tfoot") or all(not t for t in texts):
            continue
        # Blank numbered placeholders may carry zeros in the numeric columns.
        if len(texts) == 7 and not texts[1] and all(t in ("", "0", "0.00") for t in texts[2:]):
            continue
        if len(texts) != 7 or not texts[0].isdigit():
            # Recognized footer/header rows only; unknown populated rows are review issues.
            if any(t in ("total", "grand total", "s.no", "s.no.", "sr. no.") for t in map(label_key, texts)):
                continue
            issues.append(Issue("incomplete_line", "Unrecognized populated item-table row"))
            continue
        if any(not t for t in texts[1:]):
            issues.append(Issue("incomplete_line", f"Item row {texts[0]} has missing values"))
            continue
        codes = re.findall(r"\[\s*(SKU[A-Za-z0-9_-]+)\s*\]", texts[1], flags=re.I)
        sku = codes[0] if len(codes) == 1 else ""
        if not sku:
            issues.append(Issue("ambiguous_sku", f"Item row {texts[0]} lacks one bracketed SKU code"))
        try:
            for raw in texts[2:]:
                decimal_value(raw)
        except DataError:
            issues.append(Issue("invalid_line_number", f"Item row {texts[0]} has invalid numeric data"))
            continue
        lines.append(Line(sku, texts[1], *texts[2:]))
    if not lines:
        issues.append(Issue("no_lines", "No valid item lines found"))
    footer = soup.find(id="divGrandTotal")
    footer_raw = footer.get_text(" ", strip=True) if footer else None
    try:
        if footer_raw is None:
            raise DataError("Missing footer")
        decimal_value(footer_raw)
    except DataError:
        issues.append(Issue("invalid_footer", "Missing/invalid divGrandTotal decimal"))
    return Details(metadata, lines, footer_raw, issues)

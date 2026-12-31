"""Parse the commercial report independently of the seven-column detail view."""
from __future__ import annotations

import re
from decimal import Decimal
from bs4 import BeautifulSoup

from ..domain import DataError, RetryableRead, decimal_value, normalize
from .parsers import check_login, label_key


COLUMNS = ["product code/description", "bar code", "hs code", "ctn size", "ctn", "unit",
           "rp per unit exc. tax", "tp per unit exc.tax", "gross amount", "to %", "to amount",
           "total discount", "gross amount after discount", "gst 18%", "further tax 4%",
           "invoice amount", "non atl 2.50%", "net amount"]
MONEY_COLUMNS = COLUMNS[6:]
COMPACT_TEMPLATE = 'compact-pieces-v1'
MAX_SETTLEMENT_ROUNDING = Decimal('0.50')
COMPACT_COLUMNS = ['item / product name', 'sku code', 'ctn', 'pcs', 'free units',
                   't.p. per box', 'gross amount', 'total discount', 'net amount', 'n.p per box']


def printed_total_raw(report):
    return report.get('printed_net_amount_raw', report['totals']['net amount'])


def printed_total_matches(report, amount):
    """Whole-rupee printing is allowed only for the recognized compact layout."""
    raw = printed_total_raw(report)
    printed = report_decimal(raw)
    if report.get('template') == COMPACT_TEMPLATE and '.' not in raw:
        return abs(printed - amount) <= MAX_SETTLEMENT_ROUNDING
    return abs(printed - amount) <= Decimal('0.01')


def advance_tax_info(report):
    """Read the invoice's own category; never infer filer status from a name."""
    return _tax_header(list(report['totals']))


def _tax_header(headers):
    matches = []
    for header in headers:
        match = re.fullmatch(r'(atl|non[ -]atl)\s+(\d+(?:\.\d+)?)%', header)
        if match:
            category = 'ATL' if match[1] == 'atl' else 'Non-ATL'
            rate = decimal_value(match[2])
            expected = decimal_value('0.50' if category == 'ATL' else '2.50')
            if rate != expected:
                raise DataError('Unsupported advance-tax rate for ' + category + '; review the source invoice')
            matches.append({'column': header, 'category': category, 'rate_percent': str(expected)})
    if not matches:
        return {'column': None, 'category': 'None', 'rate_percent': '0'}
    if len(matches) != 1:
        raise DataError('Expected exactly one ATL 0.50% or Non-ATL 2.50% advance-tax column')
    return matches[0]


def report_decimal(raw: str):
    """Accept source thousands separators only when correctly grouped."""
    if not re.fullmatch(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", raw):
        raise DataError("Invalid commercial report number")
    return decimal_value(raw.replace(",", ""))


def parse_commercial(text: str) -> dict:
    check_login(text)
    soup = BeautifulSoup(text, "html.parser")
    tables = soup.select("table#report")
    if len(tables) != 1:
        raise RetryableRead(f"Expected one commercial invoice table, found {len(tables)}. Check the printable report if this persists.")
    table = tables[0]
    rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
    if not rows:
        raise DataError("Commercial invoice table is empty")
    headers = [label_key(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    if len(headers) == len(COMPACT_COLUMNS) and set(headers) == set(COMPACT_COLUMNS):
        from .commercial_compact import parse_compact
        return parse_compact(soup, rows, headers)
    from .commercial_sap import SAP_COLUMNS, parse_sap
    if tuple(headers) == SAP_COLUMNS:
        return parse_sap(soup, rows, headers)
    advance_tax = _tax_header(headers)
    expected_columns = [advance_tax['column'] if column == 'non atl 2.50%' else column
                        for column in COLUMNS if column != 'non atl 2.50%' or advance_tax['column'] is not None]
    if len(headers) != len(expected_columns) or set(headers) != set(expected_columns):
        missing = sorted(set(expected_columns) - set(headers))
        unexpected = sorted(set(headers) - set(expected_columns))
        raise DataError('Unsupported commercial invoice columns. Missing: ' + ', '.join(missing)
                        + '; unrecognized: ' + ', '.join(unexpected))
    metadata = {}
    for row in soup.select("table.storeinfo tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) == 2 and cells[0].name == "th":
            key = label_key(cells[0].get_text(" ", strip=True)).strip()
            if key in metadata:
                raise DataError("Duplicate commercial invoice identity field")
            metadata[key] = cells[1].get_text(" ", strip=True)
    required = ("invoice no #", "m/s", "date/day", "order date", "invoice status")
    if any(not metadata.get(key) for key in required):
        raise DataError("Commercial invoice identity or dates are missing")
    customer = re.fullmatch(r"(.+?)\s*\[\s*([^\[\]]+)\s*\]", metadata["m/s"])
    if not customer:
        raise DataError("Commercial invoice customer code is missing/ambiguous")
    footers = [r for r in rows if r.get("id") == "footer"]
    if len(footers) != 1:
        raise DataError("Expected one commercial invoice footer")
    items, footer = [], None
    for row in rows[1:]:
        cells = row.find_all(["td", "th"], recursive=False)
        values = [normalize(c.get_text(" ", strip=True)) for c in cells]
        if row is footers[0]:
            if len(values) != len(headers) or any(c.get("colspan", "1") not in ("", "1") for c in cells):
                raise DataError("Ambiguous commercial invoice footer columns")
            footer = dict(zip(headers, values))
            break
        if not any(values):
            continue
        if len(values) != len(headers):
            raise DataError("Incomplete commercial invoice product row")
        item = dict(zip(headers, values))
        if not re.match(r"^\d+\s+\S", item["product code/description"]):
            raise DataError("Commercial product code is missing")
        for key in expected_columns[6:]:
            report_decimal(item[key])
        items.append(item)
    if not items or footer is None:
        raise DataError("Commercial invoice products/footer are missing")
    for key in expected_columns[8:]:
        if key != "to %":
            report_decimal(footer[key])
    promotions = []
    promo_tables = [t for t in soup.select("table.FreeProducts") if "Promotions Applied" in t.get_text(" ", strip=True)]
    if len(promo_tables) != 1:
        raise DataError("Expected one commercial invoice promotion summary")
    promotion_total = None
    for row in promo_tables[0].find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != 2:
            continue
        label, raw = [normalize(c.get_text(" ", strip=True)) for c in cells]
        if label == "Discount Summary":
            continue
        report_decimal(raw)
        if label_key(label) == "total":
            if promotion_total is not None:
                raise DataError("Duplicate promotion total")
            promotion_total = raw
        else:
            promotions.append({"description": label, "amount_raw": raw})
    if promotion_total is None:
        raise DataError("Promotion total is missing")
    return {"template": "detailed-v1", "invoice_number": metadata["invoice no #"], "customer_name": normalize(customer[1]),
            "customer_code": normalize(customer[2]), "metadata": metadata, "lines": items,
            "totals": footer, "promotions": promotions, "promotion_total_raw": promotion_total,
            "advance_tax": advance_tax}

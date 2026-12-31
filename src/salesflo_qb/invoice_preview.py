"""A live, read-only review of one invoice. Never produces or sends InvoiceAdd."""
from __future__ import annotations

from decimal import Decimal
import ntpath
import re

from .domain import DataError, Invoice, check_fetch_cancelled, decimal_value, digest, normalize
from .salesflo.commercial import (COMPACT_TEMPLATE, MAX_SETTLEMENT_ROUNDING, advance_tax_info, parse_commercial,
                                 printed_total_matches, printed_total_raw, report_decimal)
from .salesflo.commercial_sap import SAP_TEMPLATE
from .salesflo.parsers import parse_details, parse_list

SUPPORTED_DISCOUNT_TYPES = frozenset(('Discount', 'NonInventory'))
SUPPORTED_ADVANCE_TAX_TYPES = frozenset(('OtherCharge', 'NonInventory'))


def settlement_adjustment(commercial):
    """Compare the verified ledger with gross less discounts plus advance tax."""
    if not commercial or 'settlement' not in commercial:
        return Decimal('0')
    totals = commercial['totals']
    tax = advance_tax_info(commercial)['column']
    base = report_decimal(totals['gross amount']) - report_decimal(totals['total discount'])
    if tax:
        base += report_decimal(totals[tax])
    target = decimal_value(commercial['settlement']['amount'])
    delta = target - base
    if (target <= 0 or target != target.quantize(Decimal('0.01'))
            or delta != delta.quantize(Decimal('0.01'))
            or abs(delta) > MAX_SETTLEMENT_ROUNDING):
        raise DataError('Settlement difference cannot be explained by rounding. Review the Salesflo bill.')
    return delta


def parse_item_names(values):
    result = {}
    for value in values:
        code, separator, name = value.partition("=")
        if not separator or not code.strip() or not name.strip() or code.strip() in result:
            raise DataError("Each --item must be a unique SKU=Exact QuickBooks FullName pair")
        result[code.strip()] = name.strip()
    return result


def list_sources(client, *, max_pages=10, rows=100, stop=None, cover_from=None):
    if not 1 <= rows <= (32000 if cover_from else 1000) or not 1 <= max_pages <= 100:
        raise DataError("Specify an invoice number, 1-100 pages and 1-1000 rows per page")
    check_fetch_cancelled(stop)
    first_raw = client.list(1, rows)
    check_fetch_cancelled(stop)
    status_filtered = getattr(client, 'filtered_status', None) == 'Serviced'
    first = parse_list(first_raw, client.config.origin, allow_empty_filtered_page=status_filtered)
    if first.number != 1 or first.total > max_pages:
        raise DataError("Invoice list exceeds preview page limit or returned an unexpected page")
    found, seen, fingerprints, hashes = [], set(), set(), []
    for number in range(1, max(1, first.total) + 1):
        check_fetch_cancelled(stop)
        raw = first_raw if number == 1 else client.list(number, rows)
        check_fetch_cancelled(stop)
        page = first if number == 1 else parse_list(raw, client.config.origin, allow_empty_filtered_page=status_filtered)
        if page.number != number or page.total != first.total or page.records != first.records:
            raise DataError("Invoice list changed during preview; retry")
        fingerprint = tuple(source.key for source in page.invoices)
        if fingerprint in fingerprints and fingerprint:
            raise DataError("Repeated invoice-list page; preview incomplete")
        fingerprints.add(fingerprint)
        hashes.append(digest(raw))
        for source in page.invoices:
            if source.key in seen:
                raise DataError("Repeated invoice in list; retry preview")
            seen.add(source.key)
            found.append(source)
    capped = status_filtered and first.total == 1 and first.records == 100 and rows > 100
    if (len(seen) > first.records and not capped) or (not status_filtered and len(seen) != first.records):
        raise DataError("Invoice-list record count is incomplete; retry preview")
    if capped and cover_from and len(found) >= rows:
        # Read past the earliest load day, including earlier invoices on that day.
        from datetime import datetime
        try:
            oldest = datetime.strptime(found[-1].created_at, '%d %b %Y %I:%M:%S %p').date()
        except ValueError:
            raise DataError('Cannot verify the Salesflo invoice history boundary.') from None
        if oldest >= cover_from:
            if rows >= 32000:
                raise DataError('Cannot verify complete loadforms for this settlement range.')
            return list_sources(client, max_pages=max_pages, rows=min(32000, rows * 2),
                                stop=stop, cover_from=cover_from)
    # Check pagination against every returned row before filtering. Keep a local
    # guard as well in case a server ignores its requested status constraint.
    return [source for source in found if source.status.casefold() == 'serviced'], hashes


def find_source(client, invoice_number, *, max_pages=10, rows=100):
    if not invoice_number.strip():
        raise DataError("Specify an invoice number")
    sources, hashes = list_sources(client, max_pages=max_pages, rows=rows)
    found = [source for source in sources if source.invoice_number == invoice_number]
    if len(found) != 1:
        raise DataError("Invoice number must identify exactly one listed invoice across distributors")
    return found[0], hashes


def _select(records, name):
    matches = [r for r in records if r["FullName"].casefold() == name.casefold()]
    if len(matches) != 1 or matches[0].get("IsActive") != "true":
        raise DataError("Explicit QuickBooks full name is missing, ambiguous or inactive: " + name)
    return matches[0]


def build_preview(invoice, commercial, qb, *, company_file, customer_name, item_names,
                  discount_name, advance_tax_name, rounding_name=None):
    if not qb.get("read_only") or ntpath.normcase(ntpath.normpath(qb["company_file"])) != ntpath.normcase(ntpath.normpath(company_file)):
        raise DataError("The open QuickBooks company file does not match --company-file")
    source, details = invoice.source, invoice.details
    compact = commercial.get('template') == COMPACT_TEMPLATE
    piece_only = compact or commercial.get('template') == SAP_TEMPLATE
    report_status = commercial['metadata'].get('invoice status')
    if details is None or source.issues or details.issues:
        raise DataError("Source invoice has missing or invalid details; review before preview")
    if (commercial["invoice_number"] != source.invoice_number
            or commercial["customer_code"] != source.customer_code
            or (report_status is None and not piece_only)
            or (report_status is not None and report_status.casefold() != source.status.casefold())
            or normalize(commercial["customer_name"]).casefold() != normalize(source.customer_name).casefold()
            or details.metadata.get("_invoice_number") != source.invoice_number
            or normalize(details.metadata.get("_customer", "")).casefold() != normalize(source.customer_name).casefold()
            or decimal_value(details.metadata.get("_total", "")) != source.amount):
        raise DataError("List, detail and commercial invoice identities/totals do not agree")
    if set(item_names) != {line.sku for line in details.lines}:
        raise DataError("Supply exactly one explicit --item mapping for every source SKU")
    rounding_verification = None
    if compact:
        from .salesflo.commercial_compact import verify_rounding
        rounding_verification = verify_rounding(invoice, commercial)
    customer = _select(qb["customers"], customer_name)
    discount = _select(qb["items"], discount_name)
    advance_tax = advance_tax_info(commercial)
    tax_column = advance_tax['column']
    if tax_column is not None and not advance_tax_name:
        raise DataError('Choose an advance-tax item when the source invoice includes advance tax')
    advance = _select(qb["items"], advance_tax_name) if tax_column is not None else None
    if (discount.get("type") not in SUPPORTED_DISCOUNT_TYPES
            or (advance is not None and advance.get("type") not in SUPPORTED_ADVANCE_TAX_TYPES)):
        raise DataError("Discount must be a Discount or Non-inventory Part item; "
                        "advance tax must be an OtherCharge or Non-inventory Part item")
    issues = []

    def issue(code, message):
        issues.append({"code": code, "message": message})

    totals = commercial["totals"]
    lines, used = [], set()
    if len(commercial["lines"]) != len(details.lines):
        raise DataError("Commercial and detail product counts differ")
    for line in details.lines:
        suffix = re.fullmatch(r"SKU(\d+)", line.sku)
        if not suffix:
            raise DataError("Unsupported source SKU code format")
        numeric_code = int(suffix[1])
        candidates = [r for r in commercial["lines"]
                      if int(r["product code/description"].split()[0]) == numeric_code]
        if len(candidates) != 1 or numeric_code in used:
            raise DataError("Cross-view product code is missing or ambiguous")
        used.add(numeric_code)
        report_line = candidates[0]
        rate = decimal_value(line.price_ex_tax_raw)
        gross = line.quantity * rate
        if commercial.get('template') == SAP_TEMPLATE:
            for field, expected, actual, tolerance in (
                ('quantity', line.quantity, report_decimal(report_line['unit']), 0),
                ('unit price', rate, report_decimal(report_line['tp per unit exc.tax']), 0),
                ('net', line.total, report_decimal(report_line['net amount']), Decimal('0.005')),
            ):
                if abs(expected - actual) > tolerance:
                    raise DataError(f'{line.sku} {field} mismatch. Invoice details {expected}, '
                                    f'SAP memo {actual}, difference {abs(expected - actual)}.')
        if piece_only and (line.quantity != report_decimal(report_line['unit'])
                        or decimal_value(line.price_tax_raw) != 0
                        or decimal_value(line.price_with_tax_raw) != rate):
            raise DataError('Piece-quantity report and detail quantities or tax amounts do not agree')
        if (line.quantity <= 0 or rate < 0 or gross != report_decimal(report_line["gross amount"])
                or rate != report_decimal(report_line["tp per unit exc.tax"])
                or abs(line.total - report_decimal(report_line["net amount"])) > Decimal("0.005")):
            raise DataError("Cross-view product quantities, prices or amounts do not agree")
        item = _select(qb["items"], item_names[line.sku])
        if item.get("type") not in ("Service", "Inventory", "NonInventory", "InventoryAssembly"):
            raise DataError("Unsupported QuickBooks product item type")
        lines.append({"kind": "product", "source_sku": line.sku,
                      "report_product": report_line["product code/description"],
                      "quickbooks_item": item, "quantity": line.quantity_raw,
                      "rate": line.price_ex_tax_raw, "amount": str(gross)})
        if item["type"] == "Service":
            issue("service_item", f"{line.sku} is a Service item; inventory is not tracked")
        if item.get("SalesTaxCodeRef/FullName"):
            issue("qb_tax_code_review", f"Review QuickBooks tax code for {item['FullName']} before posting")
    gross = sum((decimal_value(r["amount"]) for r in lines), Decimal("0"))
    discount_amount = report_decimal(totals["total discount"])
    tax_amount = report_decimal(totals[tax_column]) if tax_column is not None else Decimal('0')
    if gross != report_decimal(totals["gross amount"]) or min(discount_amount, tax_amount) < 0:
        raise DataError("Commercial invoice gross or adjustment amounts are invalid")
    lines.append({"kind": "discount", "quickbooks_item": discount, "amount": str(-discount_amount)})
    if tax_column is not None:
        lines.append({"kind": "advance_tax", "quickbooks_item": advance, "amount": str(tax_amount),
                      "category": advance_tax['category'], "rate_percent": advance_tax['rate_percent']})
    calculated = gross - discount_amount + tax_amount
    for key in ("gross amount", "total discount", "gross amount after discount", "invoice amount", tax_column, "net amount"):
        if key is None:
            continue
        line_sum = sum((report_decimal(r[key]) for r in commercial["lines"]), Decimal("0"))
        if line_sum != report_decimal(totals[key]):
            issue("report_line_sum_difference", f"{key}: product rows sum to {line_sum}; footer reports {totals[key]}")
    promo_sum = sum((report_decimal(p["amount_raw"]) for p in commercial["promotions"]), Decimal("0"))
    if promo_sum != discount_amount or report_decimal(commercial["promotion_total_raw"]) != discount_amount:
        issue("promotion_total_difference", "Promotion summary does not agree with the discount footer")
    if gross - discount_amount != report_decimal(totals["gross amount after discount"]):
        issue("discount_arithmetic_difference", "Gross less discount differs from reported discounted amount")
    expected_tax = report_decimal(totals['invoice amount']) * decimal_value(advance_tax['rate_percent']) / Decimal('100')
    if abs(tax_amount - expected_tax) > Decimal('0.01'):
        issue('advance_tax_rate_difference', f"{advance_tax['category']} {advance_tax['rate_percent']}% on the displayed invoice amount gives {expected_tax}; Salesflo reports {tax_amount}. Review before importing")
    for key in ("gst 18%", "further tax 4%"):
        if report_decimal(totals[key]) != 0:
            issue("unsupported_sales_tax", f"Additional {key} requires a separate posting design")
    printed_raw = printed_total_raw(commercial)
    if compact and not printed_total_matches(commercial, calculated):
        raise DataError('Compact invoice printed total does not match the calculated total under its rounding rule')
    adjustment = settlement_adjustment(commercial)
    if adjustment:
        if not rounding_name:
            raise DataError('Match customer/items before importing: rounding adjustment (Other Charge)')
        item = _select(qb['items'], rounding_name)
        if item.get('type') != 'OtherCharge' or item['ListID'] in {line['quickbooks_item']['ListID'] for line in lines}:
            raise DataError('Select a dedicated Other Charge item for rounding, separate from advance tax.')
        lines.append(dict(kind='rounding', quickbooks_item=item, amount=format(adjustment, '.2f')))
    elif calculated != report_decimal(printed_raw):
        issue("printed_total_difference", f"Preview {calculated} differs from printed total {printed_raw}; no balancing adjustment added")
    if details.footer_total_raw is None or calculated != decimal_value(details.footer_total_raw):
        issue("detail_footer_difference", "Preview differs from detail-view footer")
    if compact and rounding_verification:
        issue('compact_rounding_verified', 'Compact rounding verified from precise detail lines. '
              f"Rounded line nets sum to {rounding_verification['rounded_line_net_sum']}; "
              f"Gross less invoice discount before settlement rounding: {calculated}.")
    if source.amount != calculated:
        issue("source_precision_difference", f"Unrounded Salesflo total {source.amount_raw} differs from preview {calculated}")
    if not source.settlement_date:
        issue("posting_date_review", "A verified loadform settlement date is required before posting")
    issue("accounting_setup_review", "Review units, currency, tax codes and the account assigned to each adjustment item")
    issue("duplicate_check_not_performed", "Check for the manually entered invoice before any future import")
    issue("posting_unavailable", "This preview never posts; the separate guarded post-invoice command handles the supported single-invoice test")
    calculated += adjustment
    return {"result": "NOT IMPORTED", "read_only": True, "real_post_ready": False,
            "company": qb["company"], "company_file": qb["company_file"],
            "source_id": source.source_id, "source_key": source.key, "invoice_number": source.invoice_number,
            "customer": {"source_code": source.customer_code, "source_name": source.customer_name,
                         "quickbooks_customer": customer},
            "dates": {"source_business_date": source.business_date, "source_created_at": source.created_at,
                      "report_date": commercial["metadata"]["date/day"],
                      "report_order_date": commercial["metadata"].get("order date"),
                      "settlement_date": source.settlement_date, "posting_date": source.settlement_date},
            "lines": lines, "calculated_total": str(calculated), "source_total_raw": source.amount_raw,
            "rounding_verification": rounding_verification,
            "detail_footer_raw": details.footer_total_raw, "commercial_report": commercial,
            "advance_tax": {**advance_tax, 'amount': str(tax_amount), 'base_amount_raw': totals['invoice amount']},
            "printed_total_difference": str(report_decimal(printed_raw) - calculated),
            "mapping_status": "Explicit names verified live; not saved or approved for posting", "issues": issues}


def live_preview(client, invoice_number, *, inspector, company_file, customer_name, item_names,
                 discount_name, advance_tax_name, max_pages=10, rows=100):
    source, list_hashes = find_source(client, invoice_number, max_pages=max_pages, rows=rows)
    from .salesflo.payments import attach_settlements
    attach_settlements([source], client.settlement_dates())
    if not source.settlement_date:
        raise DataError('No confirmed settlement for this invoice. Check Salesflo Load Form Settlement.')
    detail_raw = client.details(source.source_id)
    report_raw = client.invoice_report(source.source_id)
    invoice = Invoice(source, parse_details(detail_raw))
    commercial = parse_commercial(report_raw)
    names = [*item_names.values(), discount_name]
    if advance_tax_info(commercial)['column'] is not None:
        if not advance_tax_name:
            raise DataError('Choose an advance-tax item when the source invoice includes advance tax')
        names.append(advance_tax_name)
    qb = inspector([customer_name], list(dict.fromkeys(names)))
    report = build_preview(invoice, commercial, qb, company_file=company_file,
                           customer_name=customer_name, item_names=item_names,
                           discount_name=discount_name, advance_tax_name=advance_tax_name)
    report["response_hashes"] = {"list_pages": list_hashes, "details": digest(detail_raw), "commercial": digest(report_raw)}
    report["source_invoice"] = invoice.to_dict()
    if "invoices" in qb:
        report["existing_invoices"] = qb["invoices"]
        report["quickbooks_preferences"] = qb.get("preferences", {})
    return report

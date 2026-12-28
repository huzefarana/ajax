from decimal import Decimal

from .domain import DataError, Invoice, Issue, decimal_value, normalize


# Phase 1 never accepts accounting guesses or enables real posting.
UNRESOLVED = {
    "currency_unconfirmed": "Currency has not been confirmed",
    "tax_unconfirmed": "Tax configuration has not been confirmed",
    "discount_rounding_unconfirmed": "Discount and rounding rules have not been confirmed",
    "units_unconfirmed": "Salesflo unit basis/conversion has not been confirmed",
    "status_unconfirmed": "Eligible sale statuses and revision/return rules have not been confirmed",
    "production_adapter_unavailable": "Phase 1 has no production QuickBooks adapter",
}


def validate(invoice: Invoice) -> list[Issue]:
    issues = list(invoice.source.issues)
    if not invoice.source.settlement_date:
        issues.append(Issue('date_unconfirmed', 'No verified loadform settlement date. Fetch again from Salesflo.'))
    issues.extend(Issue(k, v) for k, v in UNRESOLVED.items())
    details = invoice.details
    if details is None:
        return issues + [Issue("missing_details", "Invoice detail response has not been parsed")]
    issues.extend(details.issues)
    metadata = details.metadata
    for name, actual in (("invoice_number", invoice.source.invoice_number), ("customer", invoice.source.customer_name)):
        if metadata.get("_" + name) and normalize(metadata["_" + name]) != normalize(actual):
            issues.append(Issue("detail_identity_mismatch", f"Detail {name} does not match list record"))
    for label, raw in (("detail_header", metadata.get("_total")), ("footer", details.footer_total_raw)):
        if raw:
            try:
                if decimal_value(raw) != invoice.source.amount:
                    issues.append(Issue("total_discrepancy", f"{label} total {raw} differs from list total {invoice.source.amount_raw}"))
            except DataError:
                pass  # Parser already records invalid detail totals.
    for index, line in enumerate(details.lines, 1):
        if line.quantity * decimal_value(line.price_with_tax_raw) != line.total:
            issues.append(Issue("line_amount_discrepancy", f"Line {index}: quantity × displayed price differs from reported total"))
        if line.quantity <= 0 or line.total < 0:
            issues.append(Issue("nonpositive_sale", f"Line {index}: zero/negative sale or return requires review"))
    total = sum((line.total for line in details.lines), Decimal("0"))
    if total != invoice.source.amount:
        issues.append(Issue("line_sum_discrepancy", f"Line totals sum to {total}; list reports {invoice.source.amount_raw}"))
    return issues

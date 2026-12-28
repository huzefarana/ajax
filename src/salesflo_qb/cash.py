"""Company-specific Salesflo cash routing and daily consolidation."""
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
import re

from bs4 import BeautifulSoup

from .domain import DataError, Invoice, canonical_json, digest, normalize
from .salesflo.commercial import MAX_SETTLEMENT_ROUNDING, report_decimal
from .salesflo.parsers import label_key
from .salesflo.payments import Payment


def load_key(source):
    return source.origin, source.distributor, normalize(source.raw_cells[3])


def classify(html, source, report, payment):
    soup = BeautifulSoup(html, 'html.parser')
    labels = [cell for cell in soup.select('th, td')
              if label_key(cell.get_text(' ', strip=True)).strip() == 'total credit amount']
    if report['invoice_number'] != source.invoice_number or report['customer_code'] != source.customer_code:
        raise DataError('Credit information belongs to a different invoice or store.')
    load = load_key(source)[2]
    printed = re.findall(r'Load\s*Form\s*#\s*:?\s*([\w.-]+)', soup.get_text(' ', strip=True), re.I)
    if printed and printed != [load]:
        raise DataError('Load Form # differs between the invoice list and report.')
    # Some templates print only the unrounded bill. Use the matched ledger
    # for settlement, keeping the invoice-to-report check independent.
    net = report_decimal(report['totals']['net amount'])
    if abs(net - source.amount) > Decimal('0.01'):
        raise DataError('Salesflo report and invoice amounts disagree.')
    if abs(payment.amount - net) > MAX_SETTLEMENT_ROUNDING:
        raise DataError(f'Salesflo ledger amount {payment.amount} differs from invoice {net} by more than 0.50.')
    if labels:
        value = labels[0].find_next_sibling(['td', 'th']) if len(labels) == 1 else None
        if value is None or report_decimal(value.get_text(' ', strip=True)) != payment.outstanding:
            raise DataError('Total Credit Amount conflicts with the Salesflo ledger. Review manually.')
    if payment.received and payment.outstanding:
        raise DataError('Partial payment. Review manually before importing.')
    report['settlement'] = dict(amount=str(payment.amount), received=str(payment.received),
                                outstanding=str(payment.outstanding), date=payment.date, reference=payment.reference)
    return 'Cash' if payment.received else 'Credit'


def day_key(source):
    return source.origin, source.settlement_date


def partition(rows, sources, customer_id, business_id='legacy'):
    listed = defaultdict(set)
    for source in sources:
        listed[day_key(source)].add(source.key)
    by_day = defaultdict(list)
    for row in rows:
        by_day[day_key(row.source)].append(row)
    result = []
    for key, cohort in by_day.items():
        cash = [r for r in cohort if r.route == 'Cash']
        result.extend(r for r in cohort if r.route != 'Cash')
        if not cash:
            continue
        error = ''
        if not key[1] or any(load_key(r.source)[2] in ('', '-') for r in cohort):
            error = 'Missing settlement date or loadform number.'
        elif listed[key] != {r.source.key for r in cohort}:
            error = 'Incomplete settlement day. Fetch again before importing.'
        elif any(not r.route for r in cohort):
            error = 'Resolve unclassified bills for this settlement date before importing daily cash.'
        if error:
            for row in cash:
                row.reason, row.blocked = error, True
            result.extend(cash)
            continue
        result.append(group_row(cohort, customer_id, business_id))
    return result


def group_row(cohort, customer_id, business_id):
    from .batch import ReviewRow
    if len({day_key(r.source) for r in cohort}) != 1 or not cohort[0].source.settlement_date:
        raise DataError('Daily cash bills must share one verified settlement date and origin.')
    cash = sorted((r for r in cohort if r.route == 'Cash'), key=lambda r: r.source.key)
    first = cash[0].source
    day = first.settlement_date
    # Keep the marker stable if a late loadform changes the first member.
    source = replace(first, distributor='business:' + business_id, source_id='daily-cash:' + day,
                     invoice_number='CASH-' + day,
                     customer_name=f'Cash ({len(cash)} bills)', customer_code=customer_id,
                     amount_raw=str(sum(r.source.amount for r in cash)),
                     raw_cells=[r.invoice.canonical_hash for r in cash])
    total = sum(r.payment.received for r in cash)
    return ReviewRow(source, invoice=Invoice(source, None), route='Cash', members=cash, payment=Payment(total, total),
                     cohort=tuple(sorted(r.source.key for r in cohort)))


def prior_loadforms(members):
    # Previous releases used one marker per loadform. Check those markers
    # even when the local posting history isn't present on this computer.
    loads = {}
    for member in members:
        source = member.source
        load = load_key(source)[2]
        key = replace(source, source_id='cash:' + load).key
        loads[key] = load
    return [{'marker': 'Salesflo:' + key, 'number': loads[key]} for key in sorted(loads)]


def combine(row, parts):
    lines = {}
    for part in parts:
        for line in part['lines']:
            key = (line['kind'], line['quickbooks_item']['ListID'], line.get('source_sku'),
                   line.get('rate'), line.get('category'), line.get('rate_percent'))
            if key not in lines:
                lines[key] = dict(line)
            else:
                for field in ('amount', 'quantity'):
                    if field in line:
                        lines[key][field] = str(Decimal(lines[key][field]) + Decimal(line[field]))
    rounding = [line for line in lines.values() if line['kind'] == 'rounding']
    if len(rounding) > 1 or (rounding and any(
            line['kind'] != 'rounding' and line['quickbooks_item']['ListID'] == rounding[0]['quickbooks_item']['ListID']
            for line in lines.values())):
        raise DataError('Map one dedicated rounding item across all distributors for daily cash.')
    ordered = sorted((line for line in lines.values() if line['kind'] != 'rounding' or Decimal(line['amount'])),
                     key=lambda line: ('product', 'discount', 'advance_tax', 'rounding').index(line['kind']))
    total = sum(Decimal(p['calculated_total']) for p in parts)
    if total != row.payment.received or sum(Decimal(line['amount']) for line in ordered) != total:
        raise DataError('Daily cash total does not reconcile.')
    members = [{k: v for k, v in p.items() if k != 'existing_invoices'} for p in parts]
    return dict(source_key=row.source.key, invoice_number=row.source.invoice_number,
                dates={'settlement_date': row.source.settlement_date, 'posting_date': row.source.settlement_date},
                source_invoice=row.invoice.to_dict(), company_file=parts[0]['company_file'],
                cash_fingerprint=digest(canonical_json([p['source_key'] for p in parts])),
                customer={'quickbooks_customer': parts[0]['customer']['quickbooks_customer']},
                commercial_report={'cash_members': members, 'cohort': row.cohort,
                                   'loadforms': prior_loadforms(row.members)},
                existing_invoices=parts[0]['existing_invoices'], lines=ordered,
                calculated_total=str(total), issues=[i for p in parts for i in p['issues']])

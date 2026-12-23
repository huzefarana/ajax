"""Company-specific Salesflo cash routing and loadform consolidation."""
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
import re

from bs4 import BeautifulSoup

from .domain import DataError, Invoice, canonical_json, digest, normalize
from .salesflo.commercial import report_decimal
from .salesflo.parsers import label_key


def load_key(source):
    return source.origin, source.distributor, normalize(source.raw_cells[3])


def classify(html, source, report):
    soup = BeautifulSoup(html, 'html.parser')
    labels = [cell for cell in soup.select('th, td')
              if label_key(cell.get_text(' ', strip=True)).strip() == 'total credit amount']
    value = labels[0].find_next_sibling(['td', 'th']) if len(labels) == 1 else None
    if value is None:
        raise DataError('Missing or ambiguous Total Credit Amount. Check the Salesflo report.')
    amount = report_decimal(value.get_text(' ', strip=True))
    if amount < 0:
        raise DataError('Negative Total Credit Amount requires review.')
    if report['invoice_number'] != source.invoice_number or report['customer_code'] != source.customer_code:
        raise DataError('Credit information belongs to a different invoice or store.')
    load = load_key(source)[2]
    printed = re.findall(r'Load\s*Form\s*#\s*:?\s*([\w.-]+)', soup.get_text(' ', strip=True), re.I)
    if printed and printed != [load]:
        raise DataError('Load Form # differs between the invoice list and report.')
    report['credit_amount'] = str(amount)
    return 'Cash' if amount == 0 else 'Credit'


def partition(rows, sources, customer_id):
    listed = defaultdict(set)
    for source in sources:
        listed[load_key(source)].add(source.key)
    by_load = defaultdict(list)
    for row in rows:
        by_load[load_key(row.source)].append(row)
    result = []
    for key, cohort in by_load.items():
        cash = [r for r in cohort if r.route == 'Cash']
        result.extend(r for r in cohort if r.route != 'Cash')
        if not cash:
            continue
        error = ''
        if not key[2] or key[2] == '-':
            error = 'Missing Load Form #.'
        elif listed[key] != {r.source.key for r in cohort}:
            error = 'Date range excludes bills in this loadform. Widen the date range.'
        elif any(not r.route for r in cohort):
            error = 'Resolve unclassified bills in this loadform before importing cash.'
        if error:
            for row in cash:
                row.reason, row.blocked = error, True
            result.extend(cash)
            continue
        result.append(group_row(cohort, customer_id))
    return result


def group_row(cohort, customer_id):
    from .batch import ReviewRow
    cash = sorted((r for r in cohort if r.route == 'Cash'), key=lambda r: r.source.key)
    first = cash[0].source
    load = load_key(first)[2]
    # Stable across changes in membership. A late bill must not create a second group.
    source = replace(first, source_id='cash:' + load, invoice_number=load,
                     customer_name=f'Cash ({len(cash)} bills)', customer_code=customer_id,
                     amount_raw=str(sum(r.source.amount for r in cash)),
                     raw_cells=[r.invoice.canonical_hash for r in cash])
    return ReviewRow(source, invoice=Invoice(source, None), route='Cash', members=cash,
                     cohort=tuple(sorted(r.source.key for r in cohort)))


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
    ordered = sorted(lines.values(), key=lambda line: ('product', 'discount', 'advance_tax').index(line['kind']))
    total = sum(Decimal(p['calculated_total']) for p in parts)
    if sum(Decimal(line['amount']) for line in ordered) != total:
        raise DataError('Cash loadform total does not reconcile.')
    members = [{k: v for k, v in p.items() if k != 'existing_invoices'} for p in parts]
    return dict(source_key=row.source.key, invoice_number=row.source.invoice_number,
                source_invoice=row.invoice.to_dict(), company_file=parts[0]['company_file'],
                cash_fingerprint=digest(canonical_json([p['source_key'] for p in parts])),
                customer={'quickbooks_customer': parts[0]['customer']['quickbooks_customer']},
                commercial_report={'cash_members': members, 'cohort': row.cohort},
                existing_invoices=parts[0]['existing_invoices'], lines=ordered,
                calculated_total=str(total), issues=[i for p in parts for i in p['issues']])

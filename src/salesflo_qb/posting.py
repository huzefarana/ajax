"""Single-invoice Desktop posting with a durable attempt log and no blind retries."""
from __future__ import annotations

import base64
from collections import Counter
from datetime import date
from decimal import Decimal
import json
import ntpath
import os
import re
from pathlib import Path
import subprocess
import xml.etree.ElementTree as ET

from .domain import DataError, Invoice, decimal_value
from .invoice_preview import settlement_adjustment
from .quickbooks.inspect import query_xml
from .quickbooks.transactions import invoice_add_xml, parse_invoice
from .salesflo.commercial import COMPACT_TEMPLATE, advance_tax_info, printed_total_matches, report_decimal
from .salesflo.commercial_sap import verified_discount_rounding

SUPPORTED_PRODUCT_TYPES = frozenset(('Service', 'Inventory', 'NonInventory'))


def company_key(path):
    return 'QB:' + ntpath.normcase(ntpath.normpath(path))


def matching_lines(preview, transaction):
    if preview.get('cash_fingerprint') and not transaction.get('memo', '').endswith('|Cash:' + preview['cash_fingerprint']):
        return False

    def signature(line, target=False):
        item = line.get('item_id') if target else line['quickbooks_item']['ListID']
        amount = line.get('amount')
        if not item or amount is None:
            raise DataError('Incomplete transaction line')
        return item, decimal_value(amount)
    try:
        if Counter(signature(line) for line in preview['lines']) != Counter(signature(line, True) for line in transaction['lines']):
            return False
        products = [line for line in preview['lines'] if line['kind'] == 'product']
        ids = {line['quickbooks_item']['ListID'] for line in products}
        expected = Counter((line['quickbooks_item']['ListID'], decimal_value(line['quantity']),
                            decimal_value(line['rate'])) for line in products)
        actual = Counter((line['item_id'], decimal_value(line['quantity']), decimal_value(line['rate']))
                         for line in transaction['lines'] if line['item_id'] in ids)
        if actual != expected:
            return False
        return (transaction.get('txn_date') == preview['dates']['posting_date']
                and transaction['customer_id'] == preview['customer']['quickbooks_customer']['ListID']
                and decimal_value(transaction['total']) == decimal_value(preview['calculated_total'])
                and decimal_value(transaction['tax_total']) == 0)
    except (DataError, KeyError, TypeError):
        return False


def candidates(preview, invoices):
    marker = 'Salesflo:' + preview['source_key']
    customer = preview['customer']['quickbooks_customer']['ListID']
    expected = decimal_value(preview['calculated_total'])
    def belongs_to_another_source(record):
        match = re.match(r'^Salesflo:([0-9a-f]{64})(?:\||$)', record['memo'])
        return match is not None and match[1] != preview['source_key']
    return [r for r in invoices if marker in r['memo']
            or r.get('source_reference') == preview['invoice_number']
            or r['ref_number'] == preview['invoice_number']
            or (not belongs_to_another_source(r) and r['customer_id'] == customer
                and abs(decimal_value(r['total']) - expected) <= Decimal('0.01'))]


def prepare_post(preview, expected_total):
    expected = decimal_value(expected_total)
    if expected != decimal_value(preview['calculated_total']) or expected != expected.quantize(Decimal('0.01')):
        raise DataError('Preview total differs from the explicitly approved --expected-total')
    invoice = Invoice.from_dict(preview['source_invoice'])
    if invoice.source.status.casefold() != 'serviced':
        raise DataError('Only Serviced Salesflo invoices can be imported')
    if any(r['kind'] == 'product' and r['quickbooks_item']['type'] not in SUPPORTED_PRODUCT_TYPES for r in preview['lines']):
        raise DataError('Product items must be Service, Inventory Part or Non-inventory Part items')
    preferences = preview.get('quickbooks_preferences')
    if not preferences or 'SalesTaxPreferences' in preferences:
        raise DataError('This first posting test requires verified sales-tax-disabled QuickBooks preferences')
    critical = {'discount_arithmetic_difference', 'unsupported_sales_tax', 'advance_tax_rate_difference'}
    if any(issue['code'] in critical for issue in preview['issues']):
        raise DataError('Preview contains an unsupported accounting discrepancy')
    commercial = preview['commercial_report']
    approved = expected
    adjustment = settlement_adjustment(commercial)
    rounding = [line for line in preview['lines'] if line['kind'] == 'rounding']
    if (len(rounding) != int(bool(adjustment))
            or (rounding and (decimal_value(rounding[0]['amount']) != adjustment
                              or rounding[0]['quickbooks_item']['type'] != 'OtherCharge'))
            or ('settlement' in commercial and decimal_value(commercial['settlement']['amount']) != approved)
            or sum(decimal_value(line['amount']) for line in preview['lines']) != approved):
        raise DataError('Invoice lines or rounding differ from the approved settlement total.')
    # Prove the original invoice independently of the settlement adjustment.
    expected = approved - adjustment
    compact = commercial.get('template') == COMPACT_TEMPLATE
    if compact:
        from .salesflo.commercial_compact import verify_rounding
        proof = verify_rounding(invoice, commercial)
        if decimal_value(proof['calculated_total']) != expected:
            raise DataError('Compact verified total differs from the approved total')
    elif (invoice.details is None or invoice.details.footer_total_raw is None
            or abs(decimal_value(invoice.details.footer_total_raw) - expected) > Decimal('0.01')):
        raise DataError('Detail-view total is missing or differs from the approved total by more than one paisa')
    totals = commercial['totals']
    # Normalized monetary totals retain the one-paisa checks. A recognized
    # template may separately print its total rounded to a whole rupee.
    tax_column = advance_tax_info(commercial)['column']
    for key in ('gross amount', 'total discount', 'gross amount after discount', 'invoice amount', tax_column, 'net amount'):
        if key is None:
            continue
        if compact:
            continue  # Each line and invoice total was proven from precise details above.
        line_sum = sum((report_decimal(r[key]) for r in commercial['lines']), Decimal('0'))
        if abs(line_sum - report_decimal(totals[key])) > Decimal('0.01'):
            if key == 'total discount' and verified_discount_rounding(commercial):
                continue
            raise DataError('Report line/footer discrepancy exceeds one paisa')
    promo_sum = sum((report_decimal(r['amount_raw']) for r in commercial['promotions']), Decimal('0'))
    if abs(promo_sum - report_decimal(totals['total discount'])) > Decimal('0.01'):
        raise DataError('Promotion discrepancy exceeds one paisa')
    if (not printed_total_matches(commercial, expected)
            or abs(report_decimal(totals['net amount']) - expected) > Decimal('0.01')
            or abs(invoice.source.amount - expected) > Decimal('0.01')):
        raise DataError('Source total discrepancy exceeds one paisa')
    return posting_packet(preview, approved)


def posting_packet(preview, expected):
    posting_date = preview['source_invoice']['source'].get('settlement_date')
    try:
        if (date.fromisoformat(posting_date).isoformat() != posting_date
                or preview['dates']['posting_date'] != posting_date
                or preview['dates']['settlement_date'] != posting_date):
            raise ValueError
    except (TypeError, KeyError, ValueError):
        raise DataError('Missing or inconsistent loadform settlement date. Fetch again.') from None
    xml, memo = invoice_add_xml(preview, posting_date)
    return {'company_file': preview['company_file'], 'customer_id': preview['customer']['quickbooks_customer']['ListID'],
            'invoice_number': preview['invoice_number'], 'expected_total': str(expected), 'memo': memo,
            'posting_date': posting_date, 'invoice_query': query_xml('Invoice'), 'invoice_add': xml}


def desktop_write_once(packet):
    if os.name != 'nt':
        raise DataError('QuickBooks posting requires Windows')
    windows = Path(os.environ.get('SystemRoot', r'C:\Windows'))
    shell = windows / 'SysWOW64/WindowsPowerShell/v1.0/powershell.exe'
    if not shell.is_file():
        shell = windows / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = Path(__file__).with_name('quickbooks') / 'post.ps1'
    try:
        command = base64.b64encode(script.read_text(encoding='utf-8').encode('utf-16-le')).decode('ascii')
        result = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
                                input=json.dumps(packet, ensure_ascii=True), capture_output=True,
                                encoding='utf-8', timeout=180, check=False)
    except subprocess.TimeoutExpired as error:
        captured = error.stdout or b''
        if isinstance(captured, str): captured = captured.encode('utf-8')
        started = b'"event":"invoice_add_start"' in captured
        return {'result': 'error', 'write_started': started,
                'stage': 'timeout; reconcile before retry' if started else 'authorization/read preflight timeout before InvoiceAdd'}
    except OSError:
        return {'result': 'error', 'write_started': False, 'stage': 'PowerShell startup'}
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        if result.returncode or not isinstance(payload, dict):
            raise ValueError()
        return payload
    except (ValueError, IndexError):
        started = '"event":"invoice_add_start"' in result.stdout
        return {'result': 'error', 'write_started': started, 'stage': 'invalid bridge output'}


def check_members(preview, lookup):
    parts = preview['commercial_report'].get('cash_members', [])
    members = []
    group = lookup(preview['source_key'])
    for load in preview['commercial_report'].get('loadforms', []):
        prior = lookup(load['marker'].removeprefix('Salesflo:'))
        if (prior and prior['state'] not in ('failed', 'ready')) or any(
                load['marker'] in record['memo'] or load['number'] in (record.get('source_reference'), record['ref_number'])
                for record in preview['existing_invoices']):
            raise DataError('Possible previous cash import for loadform ' + load['number'] + '. Review before importing.')
    for part in parts:
        member = Invoice.from_dict(part['source_invoice'])
        state = lookup(member.source.key)
        if state and state['state'] not in ('failed', 'ready'):
            if (json.loads(state['mapping_versions']).get('cash_group') != preview['source_key']
                    or not group or group['state'] != state['state']
                    or state['source_hash'] != member.canonical_hash):
                raise DataError('Cash bill already posted, changed or unresolved: ' + member.source.invoice_number)
        if candidates(part, preview['existing_invoices']):
            raise DataError('Possible individual QuickBooks duplicate: ' + member.source.invoice_number)
        members.append(member)
    if members and group and group['state'] not in ('failed', 'ready'):
        if group['source_hash'] != Invoice.from_dict(preview['source_invoice']).canonical_hash:
            raise DataError('Daily cash bills changed. Review the prior entry.')
    return members


def post_once(preview, packet, store, *, writer=desktop_write_once):
    invoice = Invoice.from_dict(preview['source_invoice'])
    company = company_key(preview['company_file'])
    members = check_members(preview, lambda key: store.state(company, key))
    for member in members:
        store.save(member)
    store.save(invoice)

    def transition(state, **kwargs):
        store.transition(company, invoice, state, members=members, **kwargs)

    state = store.state(company, invoice.source.key)
    matches = candidates(preview, preview['existing_invoices'])
    marker = 'Salesflo:' + preview['source_key']
    if state and json.loads(state['mapping_versions']).get('cash_group') and state['state'] not in ('failed', 'ready'):
        raise DataError('This bill belongs to an existing consolidated cash invoice. Review before importing.')
    if state and state['state'] in ('source_changed', 'needs_review'):
        raise DataError('Previously imported or uncertain source requires review')
    if state and state['state'] == 'imported':
        verified = [r for r in matches if r['txn_id'] == state['txn_id'] and matching_lines(preview, r)]
        if len(verified) != 1:
            raise DataError('Saved imported transaction is missing or changed; no new invoice will be created')
        return {'result': 'already_imported', 'txn_id': state['txn_id'], 'ref_number': verified[0]['ref_number']}
    if state and state['state'] == 'posting':
        transition('outcome_unknown')
        state = store.state(company, invoice.source.key)
    recovered = [r for r in matches if marker in r['memo'] and matching_lines(preview, r)]
    if len(matches) == 1 and len(recovered) == 1:
        if not state or state['state'] not in ('posting', 'outcome_unknown'):
            transition('ready')
            transition('posting')
        transaction = recovered[0]
        transition('imported', txn_id=transaction['txn_id'], edit_sequence=transaction['edit_sequence'])
        return {'result': 'reconciled_existing', 'txn_id': transaction['txn_id'], 'ref_number': transaction['ref_number']}
    if matches:
        raise DataError('An existing or potentially duplicate invoice was found; no invoice created')
    if state and state['state'] == 'outcome_unknown':
        raise DataError('Prior write outcome is unknown with no confirmed match; manual review required before retry')
    transition('ready')
    # Persist all IDs, amounts, source and request bytes before any possible write.
    transition('posting', mapping_versions={'posting_packet': packet, 'preview': preview})
    try:
        response = writer(packet)
    except Exception:
        transition('outcome_unknown')
        raise DataError('Posting transport failed; outcome unknown. Reconcile before retry') from None
    if response.get('result') == 'duplicate':
        transition('failed')
        raise DataError('Final in-session duplicate check found an existing invoice; nothing added')
    if response.get('result') == 'error':
        target = 'outcome_unknown' if response.get('write_started', True) else 'failed'
        transition(target)
        raise DataError('QuickBooks posting stopped at ' + str(response.get('stage', 'unknown')) +
                        ' (HRESULT ' + str(response.get('hresult', 'unknown')) + '); state=' + target)
    try:
        root = ET.fromstring(response['response'])
        result = root.find('./QBXMLMsgsRs/InvoiceAddRs')
        if result is None:
            raise ValueError()
        record = result.find('InvoiceRet')
        if result.get('statusCode') != '0' and record is None:
            transition('failed')
            raise DataError('QuickBooks rejected InvoiceAdd with status ' + str(result.get('statusCode')))
        if record is None:
            raise ValueError()
        transaction = parse_invoice(record)
    except (ET.ParseError, KeyError, ValueError) as error:
        if isinstance(error, DataError) and store.state(company, invoice.source.key)['state'] == 'failed':
            raise
        transition('outcome_unknown')
        raise DataError('InvoiceAdd response could not be confirmed; outcome unknown. Do not retry blindly') from None
    verified = (result.get('statusCode') == '0' and matching_lines(preview, transaction)
                and transaction['memo'] == packet['memo'] and transaction['source_reference'] == packet['invoice_number']
                and transaction['txn_date'] == packet['posting_date'])
    transition('imported', txn_id=transaction['txn_id'], edit_sequence=transaction['edit_sequence'],
                     mapping_versions={'posting_packet': packet, 'preview': preview, 'verified': verified})
    return {'result': 'imported' if verified else 'imported_needs_review', 'txn_id': transaction['txn_id'],
            'ref_number': transaction['ref_number'], 'posting_date': transaction['txn_date'],
            'total': transaction['total'], 'expected_total': preview['calculated_total'], 'verified': verified}

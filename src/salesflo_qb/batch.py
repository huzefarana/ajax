"""Date-filtered invoice review and selected imports, independent of the GUI."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import ntpath
from pathlib import Path
import sqlite3

from .config import Config
from .domain import DataError, Invoice, canonical_json, digest
from .invoice_preview import build_preview, list_sources
from .posting import candidates, company_key, desktop_write_once, matching_lines, post_once, prepare_post
from .quickbooks.inspect import inspect_quickbooks
from .salesflo.client import Client
from .salesflo.commercial import parse_commercial, report_decimal
from .salesflo.parsers import SessionExpired, parse_details
from .storage import Store, now
from . import paths

DISCOUNT = '@adjustment:discount'
ADVANCE_TAX = '@adjustment:advance_tax'
SELECTABLE = {'Ready', 'Ready to reconcile'}


def pakistan_today():
    return datetime.now(timezone(timedelta(hours=5))).date()


def parse_date(raw):
    try:
        return datetime.strptime(raw.strip(), '%d/%m/%Y').date()
    except ValueError:
        raise DataError('Enter dates as DD/MM/YYYY, for example 25/11/2026') from None


def invoice_date(source):
    # Grid column 9 is labelled Invoice Date. Column 8 is Order Date.
    try:
        return datetime.strptime(' '.join(source.created_at.split()), '%d %b %Y %I:%M:%S %p').date()
    except ValueError:
        raise DataError('Unrecognized Salesflo Invoice Date for ' + source.invoice_number) from None


def filter_dates(sources, start, end):
    if not isinstance(start, date) or not isinstance(end, date) or start > end:
        raise DataError('The start date must be on or before the end date')
    return [s for s in sources if start <= invoice_date(s) <= end]


@dataclass
class ReviewRow:
    source: object
    invoice: Invoice | None = None
    commercial: dict | None = None
    preview: dict | None = None
    status: str = 'Needs review'
    reason: str = ''
    selected: bool = False
    reviewed_hash: str = ''
    result: dict | None = None

    @property
    def amount(self):
        return self.preview['calculated_total'] if self.preview else self.source.amount_raw


def review_hash(preview):
    return digest(canonical_json({key: preview[key] for key in
                                 ('source_key', 'source_invoice', 'commercial_report', 'company_file', 'customer', 'lines', 'calculated_total')}))


def ledger_states(path, company):
    if not Path(path).exists():
        return {}
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        return {r['invoice_key']: dict(r) for r in db.execute('SELECT * FROM sync_states WHERE company=?', (company,))}


def required_codes(invoice):
    if not invoice.details:
        raise DataError('Invoice details are unavailable')
    return [('customer', invoice.source.customer_code), *dict.fromkeys(('item', line.sku) for line in invoice.details.lines),
            ('item', DISCOUNT), ('item', ADVANCE_TAX)]


def mapped_preview(invoice, commercial, qb, store, company_file):
    company = company_key(company_file)
    resolved = {}
    for kind, code in required_codes(invoice):
        mapping = store.mapping(company, invoice, kind, code)
        if not mapping:
            label = 'invoice discount' if code == DISCOUNT else 'advance tax' if code == ADVANCE_TAX else code
            raise DataError('Match customer/items before importing: ' + label)
        if mapping['unit_conversion'] not in ('', '1', '1.0', '1.00'):
            raise DataError('This importer supports piece quantities without unit conversion only')
        records = qb['customers'] if kind == 'customer' else qb['items']
        matches = [r for r in records if r['ListID'] == mapping['list_id'] and r.get('IsActive') == 'true']
        if len(matches) != 1:
            raise DataError('Saved mapping is missing/inactive in this company: ' + code)
        resolved[kind, code] = matches[0]['FullName']
    report = build_preview(invoice, commercial, qb, company_file=company_file,
                           customer_name=resolved['customer', invoice.source.customer_code],
                           item_names={line.sku: resolved['item', line.sku] for line in invoice.details.lines},
                           discount_name=resolved['item', DISCOUNT], advance_tax_name=resolved['item', ADVANCE_TAX])
    report.update(source_invoice=invoice.to_dict(), existing_invoices=qb['invoices'], quickbooks_preferences=qb['preferences'])
    return report


class BatchService:
    def __init__(self, config_file, company_file, *, review_db=None, posting_db=None,
                 client_factory=None, inspector=inspect_quickbooks, writer=desktop_write_once):
        self.config_file, self.company_file = Path(config_file), company_file
        if review_db is None or posting_db is None:
            from .migration import initialize_data
            initialize_data()
        self.review_db = Path(review_db) if review_db is not None else paths.review_db()
        self.posting_db = Path(posting_db) if posting_db is not None else paths.posting_db()
        self.client_factory = client_factory or (lambda: Client(Config.read(self.config_file)))
        self.inspector, self.writer = inspector, writer
        self.qb = None
        self.rows = []

    def connect(self):
        qb = self.inspector(include_invoices=True, include_preferences=True)
        if self.company_file and company_key(qb['company_file']) != company_key(self.company_file):
            raise DataError('The open QuickBooks company differs from the selected company. Open the correct company first.')
        self.company_file, self.qb = qb['company_file'], qb
        return qb

    def fetch(self, start, end, progress=lambda message: None):
        filter_dates([], start, end)
        progress('Checking QuickBooks company and existing invoices…')
        self.connect()
        client = self.client_factory()
        try:
            progress('Reading Salesflo invoice dates…')
            sources, _ = list_sources(client, max_pages=100, rows=100)
            sources = filter_dates(sources, start, end)
            rows = []
            for index, source in enumerate(sources, 1):
                progress(f'Reading invoice {index} of {len(sources)}: {source.invoice_number}')
                row = ReviewRow(source)
                try:
                    row.invoice = Invoice(source, parse_details(client.details(source.source_id)))
                    row.commercial = parse_commercial(client.invoice_report(source.source_id))
                except SessionExpired:
                    raise
                except DataError as error:
                    row.reason = str(error)
                rows.append(row)
        finally:
            client.close()
        self.rows = rows
        return self.refresh()

    def refresh(self):
        states = ledger_states(self.posting_db, company_key(self.company_file))
        with Store(self.review_db) as store:
            for row in self.rows:
                row.selected, row.preview, row.reviewed_hash = False, None, ''
                if row.invoice is None or row.commercial is None:
                    continue
                store.save(row.invoice)
                try:
                    row.preview = mapped_preview(row.invoice, row.commercial, self.qb, store, self.company_file)
                    prepare_post(row.preview, row.preview['calculated_total'])
                    row.reviewed_hash = review_hash(row.preview)
                    state = states.get(row.source.key)
                    matches = candidates(row.preview, self.qb['invoices'])
                    marker = 'Salesflo:' + row.source.key
                    verified = [r for r in matches if marker in r['memo'] and matching_lines(row.preview, r)]
                    if state and (state['source_hash'] != row.invoice.canonical_hash or state['state'] in ('source_changed', 'needs_review')):
                        row.status, row.reason = 'Needs review', 'Source changed or requires manual review; not eligible for automatic import.'
                    elif state and state['state'] == 'imported':
                        if len(verified) == 1 and verified[0]['txn_id'] == state['txn_id']:
                            row.status, row.reason = 'Already imported', 'QuickBooks invoice #' + verified[0]['ref_number']
                        else:
                            row.status, row.reason = 'Needs review', 'The previously imported QuickBooks invoice is missing or changed.'
                    elif len(matches) == 1 and len(verified) == 1:
                        row.status, row.reason = 'Ready to reconcile', 'Existing source marker found; record its transaction ID without creating another invoice.'
                    elif matches:
                        row.status, row.reason = 'Needs review', 'Potential duplicate in QuickBooks; no new invoice will be created.'
                    elif state and state['state'] in ('posting', 'outcome_unknown'):
                        row.status, row.reason = 'Needs review', 'An earlier import outcome is uncertain; reconcile before retrying.'
                    else:
                        row.status, row.reason = 'Ready', 'Verified customer/items. Review invoice details before importing.'
                    row.selected = row.status in SELECTABLE
                except DataError as error:
                    row.status = 'Needs mapping' if 'Match customer/items' in str(error) else 'Needs review'
                    row.reason = str(error)
        return self.rows

    def mapping_choices(self, row):
        if row.invoice is None:
            raise DataError('No valid detail lines are available to map')
        choices, suggestions = [], {}
        for state in ledger_states(self.posting_db, company_key(self.company_file)).values():
            if state['state'] != 'imported': continue
            snapshot = json.loads(state['mapping_versions']).get('preview', {})
            previous = snapshot.get('source_invoice', {}).get('source', {})
            if (previous.get('origin'), previous.get('distributor')) != (row.source.origin, row.source.distributor): continue
            customer = snapshot.get('customer', {}).get('quickbooks_customer', {})
            if customer.get('ListID'):
                suggestions.setdefault(('customer', previous['customer_code']), set()).add(customer['ListID'])
            for line in snapshot.get('lines', []):
                code = line.get('source_sku') if line['kind'] == 'product' else DISCOUNT if line['kind'] == 'discount' else ADVANCE_TAX
                suggestions.setdefault(('item', code), set()).add(line['quickbooks_item']['ListID'])
        with Store(self.review_db) as store:
            for kind, code in required_codes(row.invoice):
                mapping = store.mapping(company_key(self.company_file), row.invoice, kind, code)
                records = self.qb['customers'] if kind == 'customer' else self.qb['items']
                if code == DISCOUNT: records = [r for r in records if r.get('type') == 'Discount']
                elif code == ADVANCE_TAX: records = [r for r in records if r.get('type') == 'OtherCharge']
                elif kind == 'item': records = [r for r in records if r.get('type') == 'Service']
                records = [r for r in records if r.get('IsActive') == 'true']
                label = row.source.customer_name if kind == 'customer' else next(
                    (line.description for line in row.invoice.details.lines if line.sku == code),
                    'Discount' if code == DISCOUNT else 'Advance tax')
                proposed = suggestions.get((kind, code), set())
                list_id = mapping['list_id'] if mapping else next(iter(proposed)) if len(proposed) == 1 else None
                choices.append({'kind': kind, 'code': code, 'label': label, 'records': records,
                                'list_id': list_id, 'suggested': not mapping and list_id is not None})
        return choices

    def save_mappings(self, row, values):
        choices = self.mapping_choices(row)
        if set(values) != {(r['kind'], r['code']) for r in choices}:
            raise DataError('Choose a QuickBooks record for every customer/item field')
        for choice in choices:
            if values[choice['kind'], choice['code']] not in {r['ListID'] for r in choice['records']}:
                raise DataError('Choose an active QuickBooks record from the dropdown')
        with Store(self.review_db) as store:
            with store.db:
                for (kind, code), list_id in values.items():
                    store.db.execute('''INSERT INTO mappings VALUES (?,?,?,?,?,?,?,1,?)
                        ON CONFLICT(company,origin,distributor,kind,source_code) DO UPDATE SET
                        list_id=excluded.list_id,unit_conversion='',version=mappings.version+1,updated_at=excluded.updated_at
                        WHERE mappings.list_id<>excluded.list_id OR mappings.unit_conversion<>'' ''',
                        (company_key(self.company_file), row.source.origin, row.source.distributor, kind, code, list_id, '', now()))
        return self.refresh()

    def import_selected(self, selected, progress=lambda message: None, stop=None):
        if not selected or len({r.source.key for r in selected}) != len(selected):
            raise DataError('Select one or more distinct ready invoices')
        if any(r not in self.rows or r.status not in SELECTABLE or not r.reviewed_hash for r in selected):
            raise DataError('Only invoices from the current ready preview can be imported')
        client = self.client_factory()
        stopped = False
        try:
            progress('Rechecking Salesflo before importing selected invoices…')
            sources, _ = list_sources(client, max_pages=100, rows=100)
            current = {s.key: s for s in sources}
            # One ledger lock covers the whole batch, including final read/write checks.
            with Store(self.posting_db) as ledger:
                for index, row in enumerate(selected, 1):
                    if stopped or (stop and stop.is_set()):
                        row.status, row.reason, row.selected = 'Not attempted', 'Stopped before this invoice. Fetch again to review.', False
                        continue
                    progress(f'Importing {index} of {len(selected)}: {row.source.invoice_number}. Complete any QuickBooks authorization prompt.')
                    try:
                        source = current.get(row.source.key)
                        if source is None: raise DataError('Invoice is no longer listed in Salesflo; fetch again.')
                        invoice = Invoice(source, parse_details(client.details(source.source_id)))
                        commercial = parse_commercial(client.invoice_report(source.source_id))
                        qb = self.inspector(include_invoices=True, include_preferences=True)
                        with Store(self.review_db) as store:
                            preview = mapped_preview(invoice, commercial, qb, store, self.company_file)
                        if review_hash(preview) != row.reviewed_hash:
                            raise DataError('Invoice, mapping or QuickBooks setup changed since preview. Fetch again before importing.')
                        packet = prepare_post(preview, row.preview['calculated_total'])
                        result = post_once(preview, packet, ledger, writer=self.writer)
                        row.result, row.selected = result, False
                        if result['result'] == 'imported':
                            row.status, row.reason = 'Imported', 'QuickBooks invoice #' + result['ref_number']
                        elif result['result'] in ('already_imported', 'reconciled_existing'):
                            row.status, row.reason = 'Already imported', 'QuickBooks invoice #' + result['ref_number'] + '; no second copy created.'
                        else:
                            row.status, row.reason, stopped = 'Needs review', 'Created in QuickBooks with unexpected values. Do not retry.', True
                    except DataError as error:
                        state = ledger.state(company_key(self.company_file), row.source.key)
                        uncertain = state and state['state'] in ('posting', 'outcome_unknown')
                        row.status, row.reason, row.selected = 'Outcome unknown' if uncertain else 'Failed', str(error), False
                        stopped = bool(uncertain or isinstance(error, SessionExpired) or 'posting stopped' in str(error))
                    except (OSError, sqlite3.Error):
                        row.status, row.reason, row.selected = 'Needs review', 'Local storage failed. Reconcile this invoice before retrying; remaining invoices were stopped.', False
                        stopped = True
                    progress(f"{row.source.invoice_number}: {row.status} — {row.reason}")
        finally:
            client.close()
        return self.rows

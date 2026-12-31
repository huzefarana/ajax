"""Date-filtered invoice review and selected imports, independent of the GUI."""
from __future__ import annotations

from dataclasses import dataclass, replace
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, SimpleQueue
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from time import monotonic

from .config import Config
from .domain import DataError, FetchCancelled, Invoice, RetryableRead, canonical_json, check_fetch_cancelled, digest
from .invoice_preview import (SUPPORTED_ADVANCE_TAX_TYPES, SUPPORTED_DISCOUNT_TYPES, build_preview,
                              list_sources, settlement_adjustment)
from .posting import SUPPORTED_PRODUCT_TYPES, candidates, company_key, desktop_write_once, matching_lines, post_once, prepare_post
from .salesflo.client import Client, FetchMetrics
from .salesflo.commercial import advance_tax_info, parse_commercial, report_decimal
from .salesflo.parsers import SessionExpired, parse_details
from .salesflo.payments import Payment, attach_settlements
from .storage import Store
from . import paths, cash
from .posting import check_members, posting_packet

DISCOUNT = '@adjustment:discount'
ADVANCE_TAX = '@adjustment:advance_tax'
ROUNDING = '@adjustment:rounding'
ADJUSTMENTS = {DISCOUNT: 'Discount', ADVANCE_TAX: 'Advance tax', ROUNDING: 'Rounding adjustment (Other Charge)'}
SELECTABLE = {'Ready', 'Ready to reconcile'}


def pakistan_today():
    return datetime.now(timezone(timedelta(hours=5))).date()


def previous_working_day(today):
    return today - timedelta(days=2 if today.weekday() == 0 else 1)


def parse_date(raw):
    try:
        return datetime.strptime(raw.strip(), '%d/%m/%Y').date()
    except ValueError:
        raise DataError('Enter dates as DD/MM/YYYY, for example 25/11/2026') from None


def _duration(seconds):
    if seconds is None:
        return 'estimating'
    minutes, seconds = divmod(int(seconds), 60)
    return f'{minutes:02d}:{seconds:02d}'


def settled_sources(client, start, end, stop=None):
    dates, earliest_load = client.settlement_window(start, end)
    check_fetch_cancelled(stop)
    if not dates:
        return []
    sources, _ = list_sources(client, max_pages=100, rows=1000, stop=stop, cover_from=earliest_load)
    attach_settlements(sources, dates)
    return [s for s in sources if s.settlement_date and start.isoformat() <= s.settlement_date <= end.isoformat()]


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
    route: str = ''
    members: list | None = None
    cohort: tuple = ()
    blocked: bool = False
    payment: Payment | None = None
    retryable: bool = False

    @property
    def amount(self):
        if self.preview:
            return self.preview['calculated_total']
        if self.route and self.payment:
            return str(self.payment.amount)
        return self.source.amount_raw


def review_hash(preview):
    return digest(canonical_json({key: preview[key] for key in
                                 ('source_key', 'source_invoice', 'commercial_report', 'company_file', 'customer', 'lines', 'calculated_total')}))


def ledger_states(path, company, business_id='legacy'):
    if not Path(path).exists():
        return {}
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        columns = {r[1] for r in db.execute('PRAGMA table_info(sync_states)')}
        if 'business_id' not in columns:
            if business_id != 'legacy': return {}
            rows = db.execute('SELECT * FROM sync_states WHERE company=?', (company,))
        else:
            rows = db.execute('SELECT * FROM sync_states WHERE company=? AND business_id=?', (company, business_id))
        return {r['invoice_key']: dict(r) for r in rows}


def mapping_key(choice):
    return choice.get('mapping_key', (choice['kind'], choice['code']))


def required_codes(invoice, commercial=None):
    if not invoice.details:
        raise DataError('Invoice details are unavailable')
    codes = [('customer', invoice.source.customer_code), *dict.fromkeys(('item', line.sku) for line in invoice.details.lines),
             ('item', DISCOUNT)]
    if commercial is None or advance_tax_info(commercial)['column'] is not None:
        codes.append(('item', ADVANCE_TAX))
    if settlement_adjustment(commercial):
        codes.append(('item', ROUNDING))
    return codes


def mapped_preview(invoice, commercial, qb, store, company_file, cash_id=None):
    company = company_key(company_file)
    resolved = {}
    for kind, code in required_codes(invoice, commercial):
        mapping = ({'list_id': cash_id, 'unit_conversion': ''} if cash_id and kind == 'customer'
                   else store.mapping(company, invoice, kind, code))
        if not mapping:
            label = ADJUSTMENTS.get(code, code)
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
                           discount_name=resolved['item', DISCOUNT], advance_tax_name=resolved.get(('item', ADVANCE_TAX)),
                           rounding_name=resolved.get(('item', ROUNDING)))
    report.update(source_invoice=invoice.to_dict(), existing_invoices=qb['invoices'], quickbooks_preferences=qb['preferences'])
    return report


class BatchService:
    def __init__(self, config_file, company_file, *, review_db=None, posting_db=None,
                 client_factory=None, inspector=None, writer=desktop_write_once, business_id='legacy'):
        self.business_id = business_id
        self.cash_id = None
        self.config_file, self.company_file = Path(config_file), company_file
        if review_db is None or posting_db is None:
            from .migration import initialize_data
            initialize_data()
        self.review_db = Path(review_db) if review_db is not None else paths.review_db()
        self.posting_db = Path(posting_db) if posting_db is not None else paths.posting_db()
        self.client_factory = client_factory
        self._salesflo = None
        self.metrics = FetchMetrics()
        self._retry_batch = None
        self.session_warning = ''
        if inspector is None:
            from .quickbooks.reader import QuickBooksReader
            inspector = QuickBooksReader()
        self.inspector, self.writer = inspector, writer
        self.qb = None
        self.rows = []
        self._catalog = None
        self._catalog_loaded_at = 0
        self._hydrated_ids = set()
        self._header_snapshot = False

    def close_salesflo(self):
        if self._salesflo is not None:
            self._salesflo.close()
            self._salesflo = None

    @contextmanager
    def salesflo_client(self, stop=None):
        self.session_warning = ''
        if self.client_factory is not None:
            with closing(self.client_factory()) as client:
                client.stop = stop
                yield client
            return
        try:
            config = Config.read(self.config_file)
            if self._salesflo is None or self._salesflo.config != config:
                self.close_salesflo()
                self._salesflo = Client(config)
            client = self._salesflo
            client.stop = stop
            try:
                yield client
            finally:
                # Reuse the connection, never evidence from a previous operation.
                client.ledgers = None
                client.stop = None
                client.metrics = None
                client.defer_retries = False
        except Exception:
            self.close_salesflo()
            raise
        try:
            client.save_refresh(self.config_file)
        except (DataError, OSError):
            # A save failure must never turn a completed import into a failed one.
            self.session_warning = 'Could not save the refreshed Salesflo session. You may need to reconnect.'

    def close(self):
        self.close_salesflo()
        close = getattr(self.inspector, 'close', None)
        if close:
            close()
        self.qb, self._catalog = None, None
        self._hydrated_ids.clear()

    def store(self, path):
        return Store(path, business_id=self.business_id)

    def check_business(self):
        from .businesses import Businesses
        profiles = Businesses(self.review_db).all()
        business = next((b for b in profiles if b['business_id'] == self.business_id), None)
        if business is None:
            if self.business_id != 'legacy':
                raise DataError('Select a saved business before connecting.')
            return  # Backwards-compatible CLI and offline legacy stores.
        if Config.read(self.config_file, use_saved_session=False).origin != business['origin']:
            raise DataError('The Salesflo configuration differs from the selected business subdomain.')
        if self.config_file.resolve() != Path(business['config_file']).resolve():
            raise DataError('The Salesflo session file differs from the saved business settings.')
        if business['company_file'] and company_key(business['company_file']) != company_key(self.company_file):
            raise DataError('The QuickBooks company differs from the saved business settings.')

    def connect(self):
        self.check_business()
        self.qb = None
        try:
            qb = self.inspector(include_lists=False, expected_company=self.company_file)
        except Exception:
            self.close()
            raise
        if self.company_file and company_key(qb['company_file']) != company_key(self.company_file):
            self.close()
            raise DataError('The open QuickBooks company differs from the selected company. Open the correct company first.')
        self.company_file, self.qb = qb['company_file'], qb
        return qb

    def load_snapshot(self, progress):
        self.check_business()
        refresh_catalog = (self._catalog is None or self._catalog['company'] != company_key(self.company_file)
                           or monotonic() - self._catalog_loaded_at >= 300)
        progress('Reading QuickBooks invoice headers' + (' and customer/item lists…' if refresh_catalog else ' using cached customer/item lists…'))
        try:
            qb = self.inspector(include_lists=refresh_catalog, include_invoices=True, include_preferences=True,
                                invoice_lines=False, expected_company=self.company_file)
            if company_key(qb['company_file']) != company_key(self.company_file):
                raise DataError('The open QuickBooks company differs from the selected company. Open the correct company first.')
            if refresh_catalog:
                self._catalog = {'company': company_key(self.company_file),
                                 'customers': qb['customers'], 'items': qb['items']}
                self._catalog_loaded_at = monotonic()
            else:
                qb.update(customers=self._catalog['customers'], items=self._catalog['items'])
            self.qb = qb
            self._header_snapshot = True
            self._hydrated_ids = set()
        except Exception:
            self.close()
            raise

    def cash_options(self):
        self.check_business()
        qb = self.inspector(expected_company=self.company_file)
        if company_key(qb['company_file']) != company_key(self.company_file):
            raise DataError('QuickBooks company changed. Reconnect.')
        with self.store(self.review_db) as store:
            saved = store.cash_customer(company_key(self.company_file))
        return {r['FullName']: r['ListID'] for r in qb['customers'] if r.get('IsActive') == 'true'}, saved

    def save_cash_option(self, customer_id):
        with self.store(self.review_db) as store:
            store.set_cash_customer(company_key(self.company_file), customer_id)
        self.rows = []
        self._catalog = None

    def read_row(self, client, source, stop=None):
        details = client.details(source.source_id)
        try:
            parsed = parse_details(details)
            if any(issue.code in ('no_lines', 'incomplete_line', 'invalid_footer') for issue in parsed.issues):
                raise RetryableRead('Invoice details: incomplete SKU rows or missing total.')
        except RetryableRead:
            if getattr(client, 'metrics', None):
                client.metrics.invalid_response('Invoice details')
            raise
        invoice = Invoice(source, parsed)
        check_fetch_cancelled(stop)
        html = client.invoice_report(source.source_id)
        try:
            report = parse_commercial(html)
        except RetryableRead:
            if getattr(client, 'metrics', None):
                client.metrics.invalid_response('Invoice report')
            raise
        check_fetch_cancelled(stop)
        row = ReviewRow(source, invoice, report)
        row.payment = client.payment(source)
        try:
            row.route = cash.classify(html, source, report, row.payment)
        except DataError as error:
            row.blocked, row.reason = True, str(error)
        return row

    def preview_row(self, row, qb, store):
        if store.cash_customer(company_key(self.company_file)) != self.cash_id:
            raise DataError('Cash settings changed. Fetch again.')
        if not row.members:
            return mapped_preview(row.invoice, row.commercial, qb, store, self.company_file)
        parts = []
        for member in row.members:
            part = mapped_preview(member.invoice, member.commercial, qb, store, self.company_file, self.cash_id)
            prepare_post(part, part['calculated_total'])
            parts.append(part)
        return cash.combine(row, parts)

    def hydrate_candidates(self):
        if not self._header_snapshot:
            return
        wanted = set()
        with self.store(self.review_db) as store:
            for row in self.rows:
                if row.blocked or row.invoice is None or (not row.members and row.commercial is None):
                    continue
                try:
                    preview = self.preview_row(row, self.qb, store)
                except DataError:
                    continue  # Unmapped invoices cannot be reviewed or imported yet.
                wanted.update(record['txn_id'] for record in candidates(preview, self.qb['invoices']))
        wanted = sorted(wanted - self._hydrated_ids)
        details = {}
        try:
            for start in range(0, len(wanted), 100):
                ids = wanted[start:start + 100]
                qb = self.inspector(include_lists=False, include_invoices=True, invoice_ids=ids,
                                    expected_company=self.company_file)
                if company_key(qb['company_file']) != company_key(self.company_file):
                    raise DataError('QuickBooks company changed. Reconnect and fetch again.')
                details.update((record['txn_id'], record) for record in qb['invoices'] if record['txn_id'] in ids)
            if set(wanted) != set(details):
                raise DataError('QuickBooks invoices changed during review. Fetch again before importing.')
            self.qb['invoices'] = [details.get(record['txn_id'], record) for record in self.qb['invoices']]
            self._hydrated_ids.update(wanted)
        except Exception:
            self.close()
            raise

    def _read_invoices(self, client, sources, progress, stop, *, retry_only=False):
        def read(worker, source):
            check_fetch_cancelled(stop)
            try:
                return self.read_row(worker, source, stop)
            except (SessionExpired, FetchCancelled):
                raise
            except DataError as error:
                return ReviewRow(source, reason=str(error), retryable=isinstance(error, RetryableRead))

        if not sources:
            return []
        rows = [None] * len(sources)
        started = monotonic()
        with ExitStack() as stack:
            if isinstance(client, Client):
                stack.callback(setattr, client, 'defer_retries', client.defer_retries)
                client.defer_retries = True
            workers = [client]
            if not retry_only and len(sources) > 1 and hasattr(client, 'invoice_worker'):
                workers.append(stack.enter_context(closing(client.invoice_worker())))
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=len(workers)))

            def run(indices, retrying):
                total = len(indices)
                phase_start = monotonic()
                limit = 1 if retrying else len(workers)
                completed = failures = consecutive = 0
                pending = {}
                finished = SimpleQueue()
                queued = iter(indices)

                def report():
                    now = monotonic()
                    eta = (now - phase_start) * (total - completed) / completed if completed else None
                    operation = self.metrics.operations()
                    cooldown = getattr(client, 'cooldown', None)
                    if cooldown and cooldown.until > now:
                        operation = f'Paused {cooldown.until - now:.0f}s'
                    label = 'Retrying invoice' if retrying else 'Reading invoice'
                    progress(f'{label} {completed} of {total}  |  Read {completed-failures}  |  Failed {failures}'
                             f'  |  Remaining {total-completed}  |  Workers {len(pending)}'
                             f'  |  Elapsed {_duration(now-started)}  |  ETA {_duration(eta)}'
                             + (f'  |  {operation}' if operation else ''))

                while completed < total:
                    check_fetch_cancelled(stop)
                    for worker in workers[:limit]:
                        if len(pending) >= limit or any(w is worker for _, w in pending.values()):
                            continue
                        index = next(queued, None)
                        if index is None:
                            break
                        if retrying:
                            self.metrics.retries += 1
                        future = pool.submit(read, worker, sources[index])
                        pending[future] = (index, worker)
                        future.add_done_callback(finished.put)
                    report()
                    try:
                        future = finished.get(timeout=1)
                    except Empty:
                        continue
                    while True:
                        index, _ = pending.pop(future)
                        check_fetch_cancelled(stop)
                        row = future.result()
                        if row.retryable:
                            consecutive += 1
                            if consecutive >= 2:
                                limit = 1
                                if hasattr(client, 'cooldown'):
                                    client.cooldown.defer(3)
                                consecutive = 0
                            if retrying:
                                previous = rows[index]
                                if previous:
                                    row.reason = f'First read: {previous.reason} Retry: {row.reason}'
                                row.reason += ' Use Retry failed invoices.'
                        else:
                            consecutive = 0
                        rows[index] = row
                        failures += bool(row.reason)
                        completed += 1
                        try:
                            future = finished.get_nowait()
                        except Empty:
                            break
                report()

            run(range(len(sources)), retry_only)
            if not retry_only:
                failed = [i for i, row in enumerate(rows) if row.retryable]
                if failed:
                    run(failed, True)
        return rows

    def fetch(self, start, end, progress=lambda message: None, stop=None):
        return self._fetch(start, end, progress, stop, None)

    def retry_failed(self, start, end, progress=lambda message: None, stop=None):
        if not self._retry_batch or self._retry_batch[:2] != (start, end) or not self.rows:
            raise DataError('Fetch these settlement dates before retrying.')
        return self._fetch(start, end, progress, stop, self._retry_batch[2])

    def _fetch(self, start, end, progress, stop, previous):
        if not isinstance(start, date) or not isinstance(end, date) or start > end:
            raise DataError('The start date must be on or before the end date')
        self.rows = []
        self._retry_batch = None
        self.metrics = FetchMetrics()
        check_fetch_cancelled(stop)
        progress('Checking QuickBooks company…')
        self.connect()
        check_fetch_cancelled(stop)
        with self.salesflo_client(stop) as client:
            if isinstance(client, Client):
                client.metrics = self.metrics
            progress('Reading Salesflo settlement dates…')
            sources = settled_sources(client, start, end, stop)
            with self.store(self.review_db) as store:
                self.cash_id = store.cash_customer(company_key(self.company_file))
            if previous is None:
                rows = self._read_invoices(client, sources, progress, stop)
            else:
                cached = {row.source.key: row for row in previous}
                if len(cached) != len(sources) or any(
                        s.key not in cached or cached[s.key].source != s for s in sources):
                    raise DataError('Salesflo invoice list changed. Fetch the complete date range again.')
                failed = [s for s in sources if cached[s.key].retryable]
                fresh = self._read_invoices(client, failed, progress, stop, retry_only=True)
                cached.update((r.source.key, r) for r in fresh)
                rows = [cached[s.key] for s in sources]
        check_fetch_cancelled(stop)
        # Daily cash holds mutate rows. Keep the original evidence separate
        # so a successful retry can rebuild the complete settlement group.
        originals = [replace(r) for r in rows] if any(r.retryable for r in rows) else None
        self.rows = cash.partition(rows, sources, self.cash_id, self.business_id) if self.cash_id else rows
        try:
            if self.rows:
                self.load_snapshot(progress)
                progress('Checking possible QuickBooks duplicates…')
            else:
                self._header_snapshot = False
            result = self.refresh(stop=stop)
            check_fetch_cancelled(stop)
            if originals:
                self._retry_batch = (start, end, originals)
            return result
        except Exception:
            self.rows = []
            raise

    def refresh(self, *, stop=None):
        check_fetch_cancelled(stop)
        self.hydrate_candidates()
        states = ledger_states(self.posting_db, company_key(self.company_file), self.business_id)
        with self.store(self.review_db) as store:
            for row in self.rows:
                check_fetch_cancelled(stop)
                row.selected, row.preview, row.reviewed_hash = False, None, ''
                if row.blocked or row.invoice is None or (not row.members and row.commercial is None):
                    continue
                store.save(row.invoice)
                try:
                    row.preview = self.preview_row(row, self.qb, store)
                    if row.members:
                        check_members(row.preview, states.get)
                        self.packet(row.preview, row.preview['calculated_total'])
                    else:
                        prepare_post(row.preview, row.preview['calculated_total'])
                    row.reviewed_hash = review_hash(row.preview)
                    state = states.get(row.source.key)
                    matches = candidates(row.preview, self.qb['invoices'])
                    marker = 'Salesflo:' + row.source.key
                    verified = [r for r in matches if marker in r['memo'] and matching_lines(row.preview, r)]
                    if state and state['state'] not in ('failed', 'ready') and json.loads(state['mapping_versions']).get('cash_group'):
                        raise DataError('Previously included in a consolidated cash invoice. Review before importing.')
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
        if row.blocked:
            raise DataError(row.reason)
        if row.members:
            choices = {}
            multiple = len({member.source.distributor for member in row.members}) > 1
            for member in row.members:
                for choice in self.mapping_choices(member):
                    if choice['kind'] == 'item':
                        distributor = member.source.distributor
                        choice['distributor'] = distributor
                        if multiple:
                            choice['label'] = distributor + ' — ' + choice['label']
                            choice['mapping_key'] = ('item', choice['code'], distributor)
                        choices[distributor, choice['code']] = choice
            return list(choices.values())
        if row.invoice is None:
            raise DataError('No valid detail lines are available to map')
        choices, suggestions = [], {}
        for state in ledger_states(self.posting_db, company_key(self.company_file), self.business_id).values():
            if state['state'] != 'imported': continue
            snapshot = json.loads(state['mapping_versions']).get('preview', {})
            if snapshot.get('commercial_report', {}).get('cash_members'): continue
            previous = snapshot.get('source_invoice', {}).get('source', {})
            if (previous.get('origin'), previous.get('distributor')) != (row.source.origin, row.source.distributor): continue
            customer = snapshot.get('customer', {}).get('quickbooks_customer', {})
            if customer.get('ListID'):
                suggestions.setdefault(('customer', previous['customer_code']), set()).add(customer['ListID'])
            for line in snapshot.get('lines', []):
                code = line.get('source_sku') if line['kind'] == 'product' else '@adjustment:' + line['kind']
                suggestions.setdefault(('item', code), set()).add(line['quickbooks_item']['ListID'])
        with self.store(self.review_db) as store:
            for kind, code in required_codes(row.invoice, row.commercial):
                mapping = store.mapping(company_key(self.company_file), row.invoice, kind, code)
                records = self.qb['customers'] if kind == 'customer' else self.qb['items']
                if code == DISCOUNT: records = [r for r in records if r.get('type') in SUPPORTED_DISCOUNT_TYPES]
                elif code == ADVANCE_TAX: records = [r for r in records if r.get('type') in SUPPORTED_ADVANCE_TAX_TYPES]
                elif code == ROUNDING: records = [r for r in records if r.get('type') == 'OtherCharge']
                elif kind == 'item': records = [r for r in records if r.get('type') in SUPPORTED_PRODUCT_TYPES]
                records = [r for r in records if r.get('IsActive') == 'true']
                label = row.source.customer_name if kind == 'customer' else next(
                    (line.description for line in row.invoice.details.lines if line.sku == code),
                    ADJUSTMENTS.get(code, code))
                proposed = suggestions.get((kind, code), set())
                list_id = mapping['list_id'] if mapping else next(iter(proposed)) if len(proposed) == 1 else None
                choices.append({'kind': kind, 'code': code, 'label': label, 'records': records,
                                'list_id': list_id, 'suggested': not mapping and list_id is not None})
        return choices

    def save_mappings(self, row, values):
        choices = self.mapping_choices(row)
        if set(values) != {mapping_key(r) for r in choices}:
            raise DataError('Choose a QuickBooks record for every customer/item field')
        for choice in choices:
            if values[mapping_key(choice)] not in {r['ListID'] for r in choice['records']}:
                raise DataError('Choose an active QuickBooks record from the dropdown')
        with self.store(self.review_db) as store:
            with store.db:
                for choice in choices:
                    store.save_mapping(company_key(self.company_file), row.source.origin,
                                       choice.get('distributor', row.source.distributor),
                                       choice['kind'], choice['code'], values[mapping_key(choice)])
        return self.refresh()

    def create_missing_records(self, row, margin, template_id, *, creator=None):
        from .quickbooks.catalog import create_missing, desktop_create
        if row.blocked:
            raise DataError(row.reason)
        if row.members:
            raise DataError('Use Match customer / items to select existing items for the daily cash invoice.')
        if row not in self.rows:
            raise DataError('Choose an invoice from the current fetch.')
        self.connect()
        self._catalog = None
        self.load_snapshot(lambda message: None)
        try:
            with self.store(self.review_db) as store:
                create_missing([row], self.qb, store, self.company_file, margin, template_id,
                               writer=creator or desktop_create)
        finally:
            self._catalog = None
        self.load_snapshot(lambda message: None)
        return self.refresh()

    def packet(self, preview, total):
        parts = preview['commercial_report'].get('cash_members')
        if not parts:
            return prepare_post(preview, total)
        if Decimal(total) != Decimal(preview['calculated_total']):
            raise DataError('Cash total changed since review.')
        packet = posting_packet(preview, Decimal(total))
        packet['members'] = [{'marker': 'Salesflo:' + p['source_key'], 'number': p['invoice_number']}
                             for p in parts]
        packet['members'].extend(preview['commercial_report']['loadforms'])
        return packet

    def reread(self, row, current, client):
        if not row.members:
            source = current.get(row.source.key)
            if source is None:
                raise DataError('Invoice is no longer listed in Salesflo; fetch again.')
            fresh = self.read_row(client, source)
            if fresh.blocked:
                raise DataError(fresh.reason)
            return fresh
        key = cash.day_key(row.source)
        sources = [s for s in current.values() if cash.day_key(s) == key]
        if tuple(sorted(s.key for s in sources)) != row.cohort:
            raise DataError('The bills for this settlement date changed. Fetch again.')
        cohort = [self.read_row(client, s) for s in sources]
        if any(r.blocked for r in cohort):
            raise DataError('Payment evidence for this settlement date needs review. Fetch again.')
        if {r.source.key for r in cohort if r.route == 'Cash'} != {r.source.key for r in row.members}:
            raise DataError('Cash classification changed. Fetch again.')
        return cash.group_row(cohort, self.cash_id, self.business_id)

    def import_selected(self, selected, progress=lambda message: None, stop=None):
        self.check_business()
        if not selected or len({r.source.key for r in selected}) != len(selected):
            raise DataError('Select one or more distinct ready invoices')
        if any(r not in self.rows or r.status not in SELECTABLE or not r.reviewed_hash for r in selected):
            raise DataError('Only invoices from the current ready preview can be imported')
        stopped = False
        expired = None
        with self.salesflo_client() as client:
            progress('Rechecking Salesflo before importing selected invoices…')
            days = [date.fromisoformat(row.source.settlement_date) for row in selected]
            sources = settled_sources(client, min(days), max(days))
            current = {s.key: s for s in sources}
            # One ledger lock covers the whole batch, including final read/write checks.
            with self.store(self.posting_db) as ledger:
                for index, row in enumerate(selected, 1):
                    if stopped or (stop and stop.is_set()):
                        row.status, row.reason, row.selected = 'Not attempted', 'Stopped before this invoice. Fetch again to review.', False
                        continue
                    progress(f'Importing {index} of {len(selected)}: {row.source.invoice_number}. Complete any QuickBooks authorization prompt.')
                    try:
                        original = row.members[0].source if row.members else row.source
                        now = current.get(original.key)
                        if now is None or now.settlement_date != row.source.settlement_date:
                            raise DataError('Invoice unavailable or settlement date changed. Fetch again before importing.')
                        fresh = self.reread(row, current, client)
                        if fresh.route != row.route:
                            raise DataError('Cash classification changed. Fetch again.')
                        qb = self.inspector(include_invoices=True, include_preferences=True,
                                            expected_company=self.company_file)
                        with self.store(self.review_db) as store:
                            preview = self.preview_row(fresh, qb, store)
                        if review_hash(preview) != row.reviewed_hash:
                            raise DataError('Invoice, mapping or QuickBooks setup changed since preview. Fetch again before importing.')
                        packet = self.packet(preview, row.preview['calculated_total'])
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
                        if isinstance(error, SessionExpired):
                            expired = error
                    except (OSError, sqlite3.Error):
                        row.status, row.reason, row.selected = 'Needs review', 'Local storage failed. Reconcile this invoice before retrying; remaining invoices were stopped.', False
                        stopped = True
                    progress(f"{row.source.invoice_number}: {row.status} — {row.reason}")
            if expired:
                raise expired
        return self.rows

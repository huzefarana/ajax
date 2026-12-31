import copy
from datetime import date
from decimal import Decimal
import json
from threading import Barrier, Event
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from salesflo_qb.batch import ADVANCE_TAX, DISCOUNT, BatchService, ReviewRow, parse_date
from salesflo_qb.domain import DataError, FetchCancelled, RetryableRead
from salesflo_qb.quickbooks.transactions import parse_invoice
from salesflo_qb.salesflo.parsers import parse_list
from salesflo_qb.salesflo.payments import Payment
from salesflo_qb.salesflo.client import Client as SalesfloClient
from salesflo_qb.config import Config
from salesflo_qb.salesflo.parsers import SessionExpired
from test_invoice_preview import commercial_html, commercial_without_advance_tax, preview_inputs, posting_response


@pytest.fixture
def batch_setup(tmp_path, preview_inputs, commercial_html, list_text):
    _, _, qb, _ = copy.deepcopy(preview_inputs)
    qb['invoices'] = []
    qb['preferences'] = {'AccountingPreferences': {'IsUsingAuditTrail': 'true'}}
    original = json.loads(list_text)['rows'][0]
    rows = []
    for identity, number, order, created in [('123', 'INV-TEST', '23 Nov 2026', '24 Nov 2026 08:39:27 PM'),
                                             ('124', 'INV-OTHER', '24 Nov 2026', '25 Nov 2026 08:39:27 PM')]:
        row = copy.deepcopy(original)
        row['id'] = row['cell'][0] = identity
        for index, value in {1:'Synthetic Distributor', 2:number, 3:'LF'+identity, 5:'Synthetic Store', 6:'NTEST',
                             8:order, 9:created, 10:'55.355', 11:'Serviced'}.items(): row['cell'][index] = value
        rows.append(row)
    state = {'rows': rows, 'report_suffix': '', 'calls': [], 'writes': [], 'qb': qb}
    state['settlements'] = {'LF123': '2026-11-24', 'LF124': '2026-11-25'}
    class Client:
        config = SimpleNamespace(origin='https://synthetic.invalid')
        def settlement_window(self, start, end): return state['settlements'], start
        def list(self, page, rows): return json.dumps({'page':1,'total':1,'records':len(state['rows']),'rows':state['rows']})
        def details(self, identity):
            state['calls'].append(('details', identity))
            number = next(row['cell'][2] for row in state['rows'] if row['id'] == identity)
            meta = ''.join(f'<div><span class="FieldTitle">{key}</span><span class="FieldValue">{value}</span></div>'
                           for key,value in [('Invoice Number:',number), ('Store Name:','Synthetic Store'), ('Invoice Total With Tax:','55.355')])
            def row(values): return '<tr>' + ''.join('<td>'+v+'</td>' for v in values) + '</tr>'
            return (meta+'<table>'+row(['S#','SKU','Units','Item Price Exclude Tax','Item Price Tax','Item Price With Tax','Total'])
                    +row(['1','One [SKU00001]','2','10','0','10','18.45'])
                    +row(['2','Two [SKU00002]','4','10','0','10','36.90'])+'</table><div id="divGrandTotal">55.35</div>')
        def invoice_report(self, identity):
            number = next(row['cell'][2] for row in state['rows'] if row['id'] == identity)
            return commercial_html.replace('INV-TEST',number).replace('Promo A','Promo A'+state['report_suffix'])
        def payment(self, source):
            amount = source.amount.quantize(Decimal('0.01'))
            return Payment(amount, Decimal(0))
        def close(self): pass
    def inspector(**kwargs): return copy.deepcopy(state['qb'])
    service = BatchService('unused.json', qb['company_file'], review_db=tmp_path/'review.sqlite3',
                           posting_db=tmp_path/'posting.sqlite3', client_factory=Client, inspector=inspector)
    def writer(packet):
        state['writes'].append(packet)
        preview = next(row.preview for row in service.rows if row.source.invoice_number == packet['invoice_number'])
        response = posting_response(preview,packet)
        xml=ET.fromstring(response['response'])
        xml.find('.//TxnID').text='FAKE-REAL-TXN-'+str(len(state['writes']))
        response['response']=ET.tostring(xml,encoding='unicode')
        state['qb']['invoices'].append(parse_invoice(ET.fromstring(response['response']).find('.//InvoiceRet')))
        return response
    service.writer = writer
    return service,state


def test_concurrent_invoice_reads(batch_setup, monkeypatch):
    service, state = batch_setup
    sources = [SimpleNamespace(invoice_number=str(i)) for i in range(147)]
    client = SalesfloClient(Config('https://synthetic.invalid', 'POST', 'GET', {}, {}))
    client.session.cookies.set('login', 'synthetic')
    first_pair = Barrier(2, timeout=5)
    sessions = set()
    progress = []
    def read(worker, source, stop):
        assert worker.session.cookies.get('login') == 'synthetic'
        assert worker.ledgers.entries is client.ledgers.entries
        sessions.add(worker.session)
        if int(source.invoice_number) < 2:
            first_pair.wait()
        if source.invoice_number == '6':
            raise DataError('invalid invoice')
        return ReviewRow(source)
    monkeypatch.setattr(service, 'read_row', read)
    try:
        rows = service._read_invoices(client, sources, progress.append, None)
    finally:
        client.close()
    assert len(sessions) == 2
    assert rows[6].reason == 'invalid invoice'
    assert [row.source for row in rows] == sources
    assert progress[-1].startswith('Reading invoice 147 of 147')
    assert not state['writes']


def test_two_read_failures_slow_and_defer_retries(batch_setup, monkeypatch):
    service, _ = batch_setup
    client = SalesfloClient(Config('https://synthetic.invalid', 'POST', 'GET', {}, {}))
    pauses = []
    paused = Event()
    def defer(seconds):
        pauses.append(seconds)
        paused.set()
    monkeypatch.setattr(client.cooldown, 'defer', defer)
    sources = [SimpleNamespace(invoice_number=str(i)) for i in range(8)]
    calls = []
    progress = []
    def read(worker, source, stop):
        calls.append((worker, source))
        if int(source.invoice_number) < 2 and not paused.is_set():
            raise RetryableRead('Customer ledger: Read timeout')
        assert paused.wait(5)
        return ReviewRow(source)
    monkeypatch.setattr(service, 'read_row', read)
    try:
        rows = service._read_invoices(client, sources, progress.append, None)
    finally:
        client.close()
    assert pauses == [3]
    assert all(worker is client for worker, _ in calls[3:])
    assert [s for _, s in calls[-2:]] == sources[:2]
    assert [r.source for r in rows] == sources and not any(r.retryable for r in rows)
    assert any('Retrying invoice' in p and 'ETA' in p for p in progress)


@pytest.mark.parametrize('changed', [False, True])
def test_retry_failed_only_and_rebuild_cash(batch_setup, monkeypatch, changed):
    service, state = batch_setup
    state['settlements']['LF124'] = '2026-11-24'
    service.save_cash_option('cash-id')
    client = service.client_factory()
    original = client.details
    attempts = []
    def details(identity):
        attempts.append(identity)
        if identity == '124' and attempts.count(identity) <= 2:
            return '<html>temporarily unavailable</html>'
        return original(identity)
    monkeypatch.setattr(client, 'details', details)
    monkeypatch.setattr(client, 'payment', lambda s: Payment(Decimal('55.35'), Decimal('55.35')))
    monkeypatch.setattr(service, 'client_factory', lambda: client)
    day = date(2026,11,24)
    rows = service.fetch(day, day)
    assert attempts == ['123','124','124']
    assert sum(r.retryable for r in rows) == 1
    assert any('Daily cash is on hold' in r.reason for r in rows)
    if changed:
        state['rows'][0]['cell'][2] = 'CHANGED'
        with pytest.raises(DataError, match='list changed'):
            service.retry_failed(day, day)
        assert not service.rows
    else:
        group, = service.retry_failed(day, day)
        assert len(group.members) == 2 and not group.blocked
        assert attempts == ['123','124','124','124']
    assert not state['writes']


@pytest.mark.parametrize('failure', [SessionExpired, FetchCancelled])
def test_concurrent_fetch_aborts(batch_setup, monkeypatch, failure):
    service, state = batch_setup
    client = service.client_factory()
    client.invoice_worker = service.client_factory
    stop = Event()
    started = Barrier(2, timeout=5)
    def read(worker, source, cancel):
        started.wait()
        if failure is FetchCancelled:
            cancel.set()
            return source
        raise SessionExpired('expired')
    monkeypatch.setattr(service, 'client_factory', lambda: client)
    monkeypatch.setattr(service, 'read_row', read)
    with pytest.raises(failure):
        service.fetch(date(2026,11,24), date(2026,11,25), stop=stop)
    assert not service.rows and not state['writes']


def save_matches(service, row):
    names = {'SKU00001':'Product One','SKU00002':'Product Two',DISCOUNT:'disc',ADVANCE_TAX:'adv-tax','NTEST':'Synthetic Store'}
    choices = service.mapping_choices(row)
    values = {(c['kind'],c['code']):next(r['ListID'] for r in c['records'] if r['FullName']==names[c['code']]) for c in choices}
    return service.save_mappings(row,values)


def track_quickbooks_reads(service):
    reads, inspector = [], service.inspector
    def inspect(**kwargs):
        reads.append(kwargs)
        qb = inspector(**kwargs)
        if not kwargs.get('include_lists', True):
            qb.update(customers=[], items=[])
        if not kwargs.get('include_invoices'):
            qb.pop('invoices', None)
        else:
            if kwargs.get('invoice_ids') is not None:
                qb['invoices'] = [r for r in qb['invoices'] if r['txn_id'] in kwargs['invoice_ids']]
            if not kwargs.get('invoice_lines', True):
                for record in qb['invoices']: record['lines'] = []
        return qb
    service.inspector = inspect
    return reads


@pytest.fixture
def cash_setup(batch_setup):
    service, state = batch_setup
    state['rows'][1]['cell'][3] = 'LF123'
    state['settlements']['LF123'] = '2026-11-25'
    service.save_cash_option(state['qb']['customers'][0]['ListID'])
    state['credit'] = {'123': '0.00', '124': '0'}
    client = service.client_factory

    class CashClient(client):
        def payment(self, source):
            credit = state['credit'].get(source.source_id)
            if credit is None:
                raise DataError('Missing ledger')
            if credit == 'partial':
                return Payment(Decimal('55.35'), Decimal('10.00'), 'CN124', '2026-11-25')
            if credit in ('0.00', '0'):
                return Payment(Decimal('55.35'), Decimal('55.35'), 'CN' + source.source_id, '2026-11-25')
            return Payment(Decimal('55.35'), Decimal(0))

        def invoice_report(self, identity):
            html = super().invoice_report(identity)
            amount = state['credit'].get(identity)
            if amount is None:
                return html
            return html + f'<table><tr><th>Total Credit Amount:</th><td>{amount}</td></tr></table>'

    service.client_factory = CashClient
    return service, state


def test_bulk_cash_import_tracks_members_and_blocks_individual_retry(cash_setup):
    service, state = cash_setup
    dates = date(2026, 11, 24), date(2026, 11, 25)
    track_quickbooks_reads(service)
    group, = service.fetch(*dates)
    assert len(group.members) == 2
    assert all(c['kind'] == 'item' for c in service.mapping_choices(group))
    save_matches(service, group)
    assert group.selected and group.amount == '110.70'
    assert [line['quantity'] for line in group.preview['lines'] if line['kind'] == 'product'] == ['4', '8']
    service.import_selected([group])
    assert group.status == 'Imported', group.reason
    assert len(state['writes']) == 1
    assert service.fetch(*dates)[0].status == 'Already imported'
    service.save_cash_option(None)
    rows = service.fetch(*dates)
    save_matches(service, rows[0])
    assert all(r.status == 'Needs review' for r in rows)


def test_daily_cash_across_three_loadforms_keeps_credit_and_other_dates_separate(cash_setup):
    service, state = cash_setup
    template = state['rows'][0]
    state['rows'] = []
    for load, paid, credit in [('A', 6, 2), ('B', 3, 1), ('C', 3, 0), ('D', 1, 0)]:
        state['settlements'][load] = '2026-11-26' if load == 'D' else '2026-11-25'
        for index in range(paid + credit):
            row = copy.deepcopy(template)
            identity = str(500 + len(state['rows']))
            row['id'] = row['cell'][0] = identity
            row['cell'][2:4] = ['INV-' + identity, load]
            state['credit'][identity] = '0' if index < paid else '55.35'
            state['rows'].append(row)
    dates = date(2026, 11, 25), date(2026, 11, 26)
    rows = service.fetch(*dates)
    assert len([r for r in rows if r.route == 'Credit' and not r.members]) == 3
    group, other = [r for r in rows if r.members]
    assert len(group.members) == 12 and len(other.members) == 1
    assert group.source.key != other.source.key
    save_matches(service, group)
    assert group.payment.received == Decimal('664.20')
    assert group.preview['customer']['quickbooks_customer']['ListID'] == service.cash_id
    state['rows'].reverse()
    service.import_selected([group])
    packet, = state['writes']
    assert packet['posting_date'] == '2026-11-25'
    assert packet['expected_total'] == '664.20'
    assert {m['number'] for m in packet['members']} == {'A', 'B', 'C'} | {
        bill.source.invoice_number for bill in group.members}


def test_daily_cash_blocks_existing_loadform_in_quickbooks(cash_setup):
    service, state = cash_setup
    state['rows'][1]['cell'][3] = 'LF124'
    day = date(2026, 11, 25)
    group, = service.fetch(day, day)
    save_matches(service, group)
    assert group.selected
    state['qb']['invoices'].append(dict(memo='', source_reference='LF124', ref_number='99',
                                       customer_id=service.cash_id, total='55.35', txn_id='prior'))
    service.import_selected([group])
    assert not state['writes'] and 'LF124' in group.reason


def test_new_loadform_after_daily_preview_blocks_import(cash_setup):
    service, state = cash_setup
    day = date(2026, 11, 25)
    group, = service.fetch(day, day)
    save_matches(service, group)
    late = copy.deepcopy(state['rows'][0])
    late['id'] = late['cell'][0] = '125'
    late['cell'][2:4] = ['INV-LATE', 'LF124']
    state['rows'].append(late)
    state['credit']['125'] = '0'
    service.import_selected([group])
    assert not state['writes'] and 'settlement date changed' in group.reason


def test_individual_cash_uses_store_and_rechecks_reference(batch_setup):
    service, state = batch_setup
    state['reference'] = 'CN1'
    class PaidClient(service.client_factory):
        def payment(self, source):
            return Payment(Decimal('55.35'), Decimal('55.35'), state['reference'], '2026-11-25')
    service.client_factory = PaidClient
    row, = service.fetch(date(2026, 11, 24), date(2026, 11, 24))
    assert row.route == 'Cash' and not row.members
    save_matches(service, row)
    assert row.preview['customer']['quickbooks_customer']['FullName'] == 'Synthetic Store'
    state['reference'] = 'CN2'
    service.import_selected([row])
    assert row.status == 'Failed' and not state['writes']


def test_mixed_loadform_and_changed_classification(cash_setup):
    service, state = cash_setup
    state['credit']['124'] = '55.35'
    state['qb']['customers'].append({'FullName': 'Bulk Cash', 'ListID': 'bulk', 'IsActive': 'true'})
    service.save_cash_option('bulk')
    rows = service.fetch(date(2026, 11, 24), date(2026, 11, 25))
    credit, group = rows
    save_matches(service, credit)
    assert credit.route == 'Credit' and group.route == 'Cash'
    assert group.amount == credit.amount == '55.35'
    assert group.preview['customer']['quickbooks_customer']['ListID'] == 'bulk'
    assert credit.preview['customer']['quickbooks_customer']['ListID'] != 'bulk'
    state['credit']['124'] = '0'
    service.import_selected(rows)
    assert not state['writes']


def test_cash_unknown_write_reconciles_all_bills_then_holds_late_bill(cash_setup):
    service, state = cash_setup
    dates = date(2026, 11, 24), date(2026, 11, 25)
    group, = service.fetch(*dates)
    save_matches(service, group)
    original = service.writer
    def interrupted(packet):
        original(packet)
        raise TimeoutError()
    service.writer = interrupted
    service.import_selected([group])
    assert group.status == 'Outcome unknown'
    group, = service.fetch(*dates)
    assert group.status == 'Ready to reconcile'
    service.import_selected([group])
    assert group.status == 'Already imported'
    late = copy.deepcopy(state['rows'][0])
    late['id'] = late['cell'][0] = '125'
    late['cell'][2] = 'INV-LATE'
    state['rows'].append(late)
    state['credit']['125'] = '0'
    group, = service.fetch(*dates)
    assert group.status == 'Needs review' and not group.selected
    assert len(state['writes']) == 1


@pytest.mark.parametrize('value', [None, 'partial'])
def test_unclassified_and_partial_loadforms_are_held(cash_setup, value):
    service, state = cash_setup
    day = date(2026, 11, 24)
    assert service.fetch(day, day) == []
    state['credit']['124'] = value
    rows = service.fetch(day, date(2026, 11, 25))
    assert len(rows) == 2 and all(r.status == 'Needs review' and not r.selected for r in rows)


def test_connect_is_identity_only_and_fetch_reuses_catalog_until_expiry(batch_setup, monkeypatch):
    service, state = batch_setup
    reads = track_quickbooks_reads(service)
    clock = [1000]
    monkeypatch.setattr('salesflo_qb.batch.monotonic', lambda: clock[0])
    service.connect()
    assert reads == [{'include_lists': False, 'expected_company': service.company_file}]
    assert service.qb['items'] == [] and 'invoices' not in service.qb
    reads.clear()
    day = date(2026,11,24)
    service.fetch(day, day)
    assert reads[-1]['include_lists'] and not reads[-1]['invoice_lines']
    service.fetch(day, day)
    assert not reads[-1]['include_lists'] and not reads[-1]['invoice_lines']
    assert service.qb['items'] and service.qb['customers']
    clock[0] += 301
    service.fetch(day, day)
    assert reads[-1]['include_lists']
    assert not state['writes']


def test_duplicate_headers_load_only_candidate_lines_including_after_mapping(batch_setup):
    service, state = batch_setup
    reads = track_quickbooks_reads(service)
    day = date(2026,11,24)
    row = service.fetch(day, day)[0]
    save_matches(service, row)
    service.import_selected([row])
    assert row.status == 'Imported'
    existing = state['qb']['invoices'][0]
    unrelated = copy.deepcopy(existing)
    unrelated.update(txn_id='UNRELATED', memo='', source_reference='', ref_number='unrelated', customer_id='OTHER')
    state['qb']['invoices'].append(unrelated)
    # Remove mappings so the initial fetch cannot resolve a candidate yet.
    with service.store(service.review_db) as store:
        with store.db: store.db.execute('DELETE FROM mappings')
    reads.clear()
    row = service.fetch(day, day)[0]
    assert row.status == 'Needs mapping'
    assert not any(read.get('invoice_ids') for read in reads)
    save_matches(service, row)
    assert row.status == 'Already imported'
    assert reads[-1]['invoice_ids'] == [existing['txn_id']]
    assert not reads[-1]['include_lists']
    assert len(state['writes']) == 1


def test_import_rechecks_items_even_when_fetch_catalog_is_cached(batch_setup):
    service, state = batch_setup
    reads = track_quickbooks_reads(service)
    day = date(2026,11,24)
    row = service.fetch(day, day)[0]
    save_matches(service, row)
    state['qb']['items'][0]['IsActive'] = 'false'
    row = service.fetch(day, day)[0]
    assert row.status == 'Ready'  # The short-lived preview catalog is cached.
    assert not reads[-1]['include_lists']
    service.import_selected([row])
    assert row.status == 'Failed' and 'inactive' in row.reason
    assert reads[-1].get('include_lists', True)
    assert not state['writes']


def test_company_change_invalidates_reader_and_catalog(batch_setup):
    service, state = batch_setup
    day = date(2026,11,24)
    service.fetch(day, day)
    assert service._catalog
    state['qb']['company_file'] = r'C:\Other.qbw'
    with pytest.raises(DataError, match='differs'):
        service.fetch(day, day)
    assert service.qb is None and service._catalog is None
    assert not state['writes']


def test_empty_salesflo_fetch_skips_catalog_and_invoice_queries(batch_setup):
    service, state = batch_setup
    reads = track_quickbooks_reads(service)
    assert service.fetch(date(2025,1,1), date(2025,1,1)) == []
    assert reads == [{'include_lists': False, 'expected_company': service.company_file}]
    assert not state['writes']


def test_disappearing_candidate_stops_review_instead_of_ignoring_duplicate(batch_setup):
    service, state = batch_setup
    day = date(2026,11,24)
    row = service.fetch(day, day)[0]
    save_matches(service, row)
    service.import_selected([row])
    assert len(state['writes']) == 1
    inspector = service.inspector
    def disappearing(**kwargs):
        qb = inspector(**kwargs)
        if kwargs.get('invoice_ids'): qb['invoices'] = []
        return qb
    service.inspector = disappearing
    with pytest.raises(DataError, match='invoices changed'):
        service.fetch(day, day)
    assert service.qb is None and service._catalog is None
    assert len(state['writes']) == 1


@pytest.mark.parametrize('fails', [False, True])
def test_gui_automatically_checks_saved_company_without_error_popup(tmp_path, monkeypatch, fails):
    tk = pytest.importorskip('tkinter')
    from salesflo_qb import gui
    try: root = tk.Tk()
    except tk.TclError: pytest.skip('Tk display unavailable')
    root.withdraw()
    services = []
    class Service:
        def __init__(self, config, company, **kwargs):
            self.company_file, self.rows, self.qb, self.closed = company, [], None, False
            services.append(self)
        def connect(self):
            if fails: raise DataError('QuickBooks unavailable; reconnect when ready.')
            self.qb = {'company_file': self.company_file, 'company': {'CompanyName': 'Saved Company'}}
            return self.qb
        def close(self): self.closed = True
    class Worker:
        def __init__(self, target, **kwargs): self.target = target
        def start(self): self.target()
    monkeypatch.setattr(gui, 'Thread', Worker)
    monkeypatch.setattr(gui.messagebox, 'showerror', lambda *a, **k: pytest.fail('Automatic connection showed a modal'))
    try:
        app = gui.App(root, service_factory=Service, settings_path=tmp_path/'settings.json')
        business = app.businesses.create('Saved', 'saved', r'C:\Saved.qbw')
        app.switch_business(business_id=business['business_id'])
        root.update_idletasks()  # Runs the startup callback scheduled by App.
        app.poll()
        assert len(services) == 1 and not app.busy
        assert app.quickbooks_badge.connection_state == ('error' if fails else 'connected')
        assert not app.automatic_connection
        app.close_service()
        assert services[0].closed
    finally:
        for timer in root.tk.call('after', 'info'): root.after_cancel(timer)
        root.destroy()


def test_no_advance_tax_skips_mapping_and_imports_without_tax_line(batch_setup, commercial_without_advance_tax, monkeypatch):
    service, state = batch_setup
    for source in state['rows']:
        source['cell'][10] = '54.00'
    state['qb']['items'] = [item for item in state['qb']['items'] if item['FullName'] != 'adv-tax']
    original_factory = service.client_factory
    def factory():
        client = original_factory()
        original_details = client.details
        client.details = lambda identity: (original_details(identity).replace('55.355', '54.00')
                                          .replace('55.35', '54.00').replace('18.45', '18.00').replace('36.90', '36.00'))
        client.invoice_report = lambda identity: commercial_without_advance_tax
        return client
    monkeypatch.setattr(service, 'client_factory', factory)
    row = service.fetch(date(2026,11,24), date(2026,11,24))[0]
    assert row.status == 'Needs mapping'
    assert ADVANCE_TAX not in [choice['code'] for choice in service.mapping_choices(row)]
    save_matches(service, row)
    assert row.status == 'Ready' and row.selected
    assert all(line['kind'] != 'advance_tax' for line in row.preview['lines'])
    service.import_selected([row])
    assert row.status == 'Imported' and len(state['writes']) == 1
    assert row.result['verified']
    assert 'adv-tax' not in state['writes'][0]['invoice_add']
    assert service.fetch(date(2026,11,24), date(2026,11,24))[0].status == 'Already imported'


def test_settlement_filter_ignores_original_invoice_and_order_dates(batch_setup):
    service,state=batch_setup
    state['rows'][0]['cell'][9] = '23 Nov 2026 08:39:27 PM'
    rows=service.fetch(date(2026,11,24),date(2026,11,24))
    assert [r.source.source_id for r in rows]==['123']
    assert rows[0].source.business_date=='23 Nov 2026'
    assert rows[0].status=='Needs mapping' and not rows[0].selected
    assert not state['writes']
    assert parse_date('24/11/2026')==date(2026,11,24)
    with pytest.raises(DataError): service.fetch(date(2026,11,25),date(2026,11,24))
    assert rows[0].source.settlement_date == '2026-11-24'
    save_matches(service, rows[0])
    state['settlements']['LF123'] = '2026-11-25'
    service.import_selected(rows)
    assert not state['writes'] and 'settlement date changed' in rows[0].reason


def test_one_settlement_day_brings_in_entire_loadform_and_dates_qb_xml(cash_setup):
    service, state = cash_setup
    day = date(2026, 11, 25)
    group, = service.fetch(day, day)
    assert len(group.members) == 2
    save_matches(service, group)
    service.import_selected([group])
    packet, = state['writes']
    assert ET.fromstring(packet['invoice_add']).findtext('.//TxnDate') == '2026-11-25'
    state['settlements'].clear()
    assert service.fetch(day, day) == []


@pytest.mark.parametrize('stage', ['before', 'pages', 'details', 'report', 'refresh'])
def test_fetch_can_be_canceled_without_leaving_importable_results(batch_setup, monkeypatch, stage):
    service, state = batch_setup
    service.fetch(date(2026,11,24), date(2026,11,25))
    stop = Event()
    client = service.client_factory()
    closed = []
    monkeypatch.setattr(client, 'close', lambda: closed.append(True))
    monkeypatch.setattr(service, 'client_factory', lambda: client)
    calls = []
    if stage == 'before':
        stop.set()
        monkeypatch.setattr(service, 'connect', lambda: pytest.fail('Connected after cancellation'))
    elif stage == 'refresh':
        original = service.store
        def store(path):
            stop.set()
            return original(path)
        monkeypatch.setattr(service, 'store', store)
    else:
        method = {'pages':'list', 'details':'details', 'report':'invoice_report'}[stage]
        original = getattr(client, method)
        def cancel(*args):
            calls.append(method)
            result = original(*args)
            stop.set()
            return result
        monkeypatch.setattr(client, method, cancel)
    with pytest.raises(FetchCancelled, match='Fetch canceled'):
        service.fetch(date(2026,11,24), date(2026,11,25), stop=stop)
    assert service.rows == [] and not state['writes']
    assert bool(closed) == (stage != 'before')
    assert len(calls) <= 1


def test_fetch_cancel_stops_before_next_list_page(batch_setup, monkeypatch):
    service, state = batch_setup
    stop = Event()
    client = service.client_factory()
    calls = []
    def listing(page, rows):
        calls.append(page)
        if page == 2:
            stop.set()
        return json.dumps({'page':page,'total':3,'records':3,'rows':[state['rows'][0]]})
    monkeypatch.setattr(client, 'list', listing)
    monkeypatch.setattr(service, 'client_factory', lambda: client)
    with pytest.raises(FetchCancelled):
        service.fetch(date(2026,11,24), date(2026,11,25), stop=stop)
    assert calls == [1, 2] and service.rows == [] and not state['writes']


def test_gui_fetch_button_cancels_then_allows_a_new_fetch(batch_setup, tmp_path, monkeypatch):
    tk = pytest.importorskip('tkinter')
    from salesflo_qb import gui
    try: root = tk.Tk()
    except tk.TclError: pytest.skip('Tk display unavailable')
    root.withdraw()
    try:
        service, state = batch_setup
        app = gui.App(root, settings_path=tmp_path/'settings.json')
        app.service = service
        monkeypatch.setattr(app, 'connection_current', lambda **kwargs: True)
        monkeypatch.setattr(gui.messagebox, 'showerror', lambda *a, **k: pytest.fail('Cancellation showed an error'))
        workers = []
        class Worker:
            def __init__(self, target, **kwargs): workers.append(target)
            def start(self): pass
        monkeypatch.setattr(gui, 'Thread', Worker)
        app.start_date.set('24/11/2026')
        app.end_date.set('25/11/2026')
        app.fetch_button.invoke()
        assert app.busy and app.fetch_button['text'] == 'Cancel fetch'
        assert str(app.fetch_button['state']) == 'normal'
        assert str(app.import_button['state']) == 'disabled'
        app.fetch_button.invoke()
        assert app.stop.is_set() and app.fetch_button['text'] == 'Canceling…'
        workers.pop()()
        app.poll()
        assert not app.busy and app.fetch_button['text'] == 'Fetch invoices'
        assert str(app.fetch_button['state']) == 'normal'
        assert app.rows == [] and service.rows == [] and app.fetched_dates is None
        assert 'Fetch canceled' in app.status.get()
        assert str(app.import_button['state']) == 'disabled'
        app.end_date.set('24/11/2026')
        app.fetch_button.invoke()
        assert not app.stop.is_set()
        workers.pop()()
        app.poll()
        assert not app.busy and len(app.rows) == 1
        assert app.fetched_dates == (date(2026,11,24), date(2026,11,24))
        assert app.fetch_button['text'] == 'Fetch invoices'
        assert str(app.retry_button['state']) == 'disabled'
        client = service.client_factory()
        original = client.invoice_report
        monkeypatch.setattr(service, 'client_factory', lambda: client)
        monkeypatch.setattr(client, 'invoice_report', lambda _: '<html>missing report</html>')
        app.fetch_button.invoke()
        workers.pop()()
        app.poll()
        assert str(app.retry_button['state']) == 'normal'
        assert '1 failed' in app.status.get()
        monkeypatch.setattr(client, 'invoice_report', original)
        app.retry_button.invoke()
        assert app.busy and str(app.retry_button['state']) == 'disabled'
        workers.pop()()
        app.poll()
        assert app.rows[0].invoice is not None
        assert str(app.retry_button['state']) == 'disabled'
        assert not state['writes']
    finally:
        for timer in root.tk.call('after', 'info'):
            root.after_cancel(timer)
        root.destroy()


def test_saved_ids_survive_rename_and_are_company_scoped(batch_setup):
    service,state=batch_setup
    row=service.fetch(date(2026,11,24),date(2026,11,24))[0]
    save_matches(service,row)
    assert row.status=='Ready' and row.selected
    service.qb['items'][0]['FullName']='Renamed Product'
    service.refresh()
    assert row.status=='Ready' and row.preview['lines'][0]['quickbooks_item']['FullName']=='Renamed Product'
    service.company_file=r'C:\Other\Other.qbw'
    service.qb['company_file']=service.company_file
    service.refresh()
    assert row.status=='Needs mapping'
    assert not state['writes']


@pytest.mark.parametrize('product_types', [('Inventory', 'Inventory'), ('Inventory', 'Service'),
                                         ('NonInventory', 'NonInventory'), ('NonInventory', 'Inventory')])
def test_inventory_parts_can_be_matched_imported_and_recognized_as_duplicates(batch_setup, product_types):
    service, state = batch_setup
    for item, kind, name in zip(state['qb']['items'], product_types,
                                ['GLOW Mi:309 FW Mens Power 75ml', 'UJOBA:183 Cream']):
        item.update(type=kind, FullName=name)
    state['qb']['items'].extend([
        {'FullName': 'Inactive inventory', 'ListID': 'INACTIVE', 'type': 'Inventory', 'IsActive': 'false'},
        {'FullName': 'Unsupported product', 'ListID': 'OTHER-CHARGE', 'type': 'OtherCharge', 'IsActive': 'true'},
        {'FullName': 'Assembly', 'ListID': 'ASSEMBLY', 'type': 'InventoryAssembly', 'IsActive': 'true'}])
    row = service.fetch(date(2026,11,24), date(2026,11,24))[0]
    choices = service.mapping_choices(row)
    noninventory_ids = {item['ListID'] for item in state['qb']['items'] if item['type'] == 'NonInventory'}
    for choice in choices:
        ids = {item['ListID'] for item in choice['records']}
        if choice['code'].startswith('SKU'):
            assert ids == {'FAKE-Product One', 'FAKE-Product Two'}
        elif choice['code'] == DISCOUNT:
            assert ids == {'FAKE-disc'} | noninventory_ids
        elif choice['code'] == ADVANCE_TAX:
            assert ids == {'FAKE-adv-tax', 'OTHER-CHARGE'} | noninventory_ids
    ids = {'SKU00001': 'FAKE-Product One', 'SKU00002': 'FAKE-Product Two',
           DISCOUNT: 'FAKE-disc', ADVANCE_TAX: 'FAKE-adv-tax', 'NTEST': 'FAKE-Synthetic Store'}
    service.save_mappings(row, {(choice['kind'], choice['code']): ids[choice['code']] for choice in choices})
    assert row.status == 'Ready' and row.selected
    assert row.preview['lines'][0]['quickbooks_item']['FullName'] == 'GLOW Mi:309 FW Mens Power 75ml'
    service.import_selected([row])
    assert row.status == 'Imported' and row.result['verified']
    xml = ET.fromstring(state['writes'][0]['invoice_add'])
    product = xml.findall('.//InvoiceLineAdd')[0]
    assert product.findtext('ItemRef/ListID') == 'FAKE-Product One'
    assert product.findtext('Quantity') == '2' and product.findtext('Rate') == '10'
    assert product.findtext('Amount') == '20'
    assert service.fetch(date(2026,11,24), date(2026,11,24))[0].status == 'Already imported'
    assert len(state['writes']) == 1


@pytest.mark.parametrize('discount_type,tax_type', [
    ('NonInventory', 'OtherCharge'), ('Discount', 'NonInventory'), ('NonInventory', 'NonInventory'),
])
def test_noninventory_adjustments_can_be_mapped_and_imported(batch_setup, discount_type, tax_type):
    service, state = batch_setup
    for item in state['qb']['items']:
        if item['FullName'] == 'disc': item['type'] = discount_type
        if item['FullName'] == 'adv-tax': item['type'] = tax_type
    state['qb']['items'].append({
        'FullName': 'Inactive adjustment', 'ListID': 'INACTIVE-ADJUSTMENT',
        'type': 'NonInventory', 'IsActive': 'false',
    })
    row = service.fetch(date(2026,11,24), date(2026,11,24))[0]
    for choice in service.mapping_choices(row):
        assert 'INACTIVE-ADJUSTMENT' not in {item['ListID'] for item in choice['records']}
    save_matches(service, row)
    assert row.status == 'Ready'
    service.import_selected([row])
    assert row.status == 'Imported' and row.result['verified']
    lines = ET.fromstring(state['writes'][0]['invoice_add']).findall('.//InvoiceLineAdd')
    for line, kind, amount in zip(lines[-2:], (discount_type, tax_type), ('-6.00', '1.35')):
        assert line.findtext('Rate') == amount
        assert line.findtext('Amount') == amount
        assert line.findtext('Quantity') == ('1' if kind == 'NonInventory' else None)
    assert service.fetch(date(2026,11,24), date(2026,11,24))[0].status == 'Already imported'
    assert len(state['writes']) == 1


def test_import_only_selected_and_skip_on_next_fetch(batch_setup):
    service,state=batch_setup
    rows=service.fetch(date(2026,11,24),date(2026,11,25))
    save_matches(service,rows[0])
    assert all(r.status=='Ready' for r in rows)
    rows[1].selected=False
    state['calls'].clear()
    service.import_selected([rows[0]])
    assert rows[0].status=='Imported'
    assert len(state['writes'])==1 and state['writes'][0]['invoice_number']=='INV-TEST'
    assert state['calls']==[('details','123')]
    assert rows[1].status=='Ready' and not rows[1].selected
    again=service.fetch(date(2026,11,24),date(2026,11,24))
    assert again[0].status=='Already imported' and not again[0].selected


def test_changed_report_is_not_posted(batch_setup):
    service,state=batch_setup
    row=service.fetch(date(2026,11,24),date(2026,11,24))[0]
    save_matches(service,row)
    state['report_suffix']=' changed'
    service.import_selected([row])
    assert row.status=='Failed' and 'changed since preview' in row.reason
    assert not state['writes']


def test_uncertain_write_stops_the_remaining_selection(batch_setup):
    service,state=batch_setup
    rows=service.fetch(date(2026,11,24),date(2026,11,25))
    save_matches(service,rows[0])
    calls=[]
    def uncertain(packet): calls.append(packet); return {'result':'error','write_started':True,'stage':'lost response'}
    service.writer=uncertain
    service.import_selected(rows)
    assert len(calls)==1
    assert rows[0].status=='Outcome unknown' and rows[1].status=='Not attempted'


def test_stop_before_first_invoice_and_wrong_company(batch_setup):
    service,state=batch_setup
    rows=service.fetch(date(2026,11,24),date(2026,11,25))
    save_matches(service,rows[0])
    stop=Event(); stop.set()
    service.import_selected(rows,stop=stop)
    assert all(row.status=='Not attempted' for row in rows) and not state['writes']
    state['qb']['company_file']=r'C:\Wrong.qbw'
    with pytest.raises(DataError,match='differs'): service.connect()


def test_missing_mapping_and_unready_row_cannot_be_imported(batch_setup):
    service,state=batch_setup
    row=service.fetch(date(2026,11,24),date(2026,11,24))[0]
    with pytest.raises(DataError,match='ready'): service.import_selected([row])
    with pytest.raises(DataError): service.save_mappings(row,{})
    assert not state['writes']


def test_non_serviced_invoices_are_skipped_before_detail_requests(batch_setup):
    service, state = batch_setup
    state['rows'][0]['cell'][11] = 'Open'
    rows = service.fetch(date(2026, 11, 24), date(2026, 11, 25))
    assert [row.source.source_id for row in rows] == ['124']
    assert state['calls'] == [('details', '124')]
    assert not state['writes']


def test_status_change_after_review_blocks_import(batch_setup):
    service, state = batch_setup
    row = service.fetch(date(2026, 11, 24), date(2026, 11, 24))[0]
    save_matches(service, row)
    state['rows'][0]['cell'][11] = 'Open'
    service.import_selected([row])
    assert row.status == 'Failed'
    assert not state['writes']


def test_gui_selection_excludes_blocked_rows_and_dates_must_be_refetched(batch_setup, tmp_path, monkeypatch):
    tk=pytest.importorskip('tkinter')
    from salesflo_qb import gui
    try: root=tk.Tk()
    except tk.TclError: pytest.skip('Tk display unavailable in this test environment')
    root.withdraw()
    try:
        service,state=batch_setup
        rows=service.fetch(date(2026,11,24),date(2026,11,25))
        save_matches(service,rows[0])
        rows[1].status,rows[1].selected='Already imported',False
        app=gui.App(root,settings_path=tmp_path/'settings.json')
        app.service,app.rows=service,rows
        app.company_file.set(service.company_file)
        app.config_file.set(str(service.config_file))
        app.fetched_dates=(date(2026,11,24),date(2026,11,25))
        app.start_date.set('24/11/2026'); app.end_date.set('25/11/2026')
        app.select_all(True)
        assert rows[0].selected and not rows[1].selected
        assert str(app.import_button['state'])=='normal'
        app.select_all(False)
        assert str(app.import_button['state'])=='disabled'
        app.tree.focus(rows[1].source.key)
        app.toggle_focused()
        assert not rows[1].selected
        app.select_all(True)
        notices=[]
        monkeypatch.setattr(gui.messagebox,'showinfo',lambda *a,**k:notices.append(a))
        monkeypatch.setattr(app,'work',lambda *a,**k:pytest.fail('Started import with stale dates'))
        app.start_date.set('25/11/2026')
        app.import_selected()
        assert notices and not state['writes']
    finally: root.destroy()


def test_prior_import_mapping_suggestions_require_explicit_save(batch_setup):
    service,state=batch_setup
    row=service.fetch(date(2026,11,24),date(2026,11,24))[0]
    save_matches(service,row)
    service.import_selected([row])
    # A second review database can suggest IDs from the successful posting
    # snapshot, but does not silently create approved reusable mappings.
    service.review_db=service.review_db.with_name('fresh-review.sqlite3')
    rows=service.fetch(date(2026,11,24),date(2026,11,24))
    assert rows[0].status=='Needs mapping'
    choices=service.mapping_choices(rows[0])
    assert all(c['suggested'] and c['list_id'] for c in choices)
    assert len(state['writes'])==1


def test_two_distinct_bills_with_same_customer_and_amount_are_separate(batch_setup):
    service,state=batch_setup
    rows=service.fetch(date(2026,11,24),date(2026,11,25))
    save_matches(service,rows[0])
    service.import_selected(rows)
    assert [r.status for r in rows]==['Imported','Imported']
    assert [p['invoice_number'] for p in state['writes']]==['INV-TEST','INV-OTHER']
    assert len({r.result['txn_id'] for r in rows})==2


def test_gui_reconnect_clears_old_selection_and_does_not_resume_import(batch_setup,tmp_path,monkeypatch):
    tk=pytest.importorskip('tkinter')
    from salesflo_qb import gui
    from salesflo_qb.salesflo import reconnect as reconnect_module
    try: root=tk.Tk()
    except tk.TclError: pytest.skip('Tk display unavailable')
    root.withdraw()
    try:
        service,state=batch_setup
        rows=service.fetch(date(2026,11,24),date(2026,11,24))
        save_matches(service,rows[0])
        app=gui.App(root,settings_path=tmp_path/'desktop-settings.json')
        monkeypatch.setattr(app, 'check_business_config', lambda: None)
        app.service,app.rows=service,rows
        app.fetched_dates=(date(2026,11,24),date(2026,11,24))
        calls=[]
        monkeypatch.setattr(reconnect_module,'reconnect',lambda path,**kwargs: {'origin':'https://synthetic.invalid','distributors':['Synthetic Distributor']})
        monkeypatch.setattr(app,'work',lambda action,done,**kwargs:calls.append((action,done,kwargs)))
        app.reconnect_salesflo()
        assert not app.rows and not service.rows and app.fetched_dates is None
        assert calls[0][2]=={'reconnecting':True}
        assert str(app.import_button['state'])=='disabled'
        calls[0][1](calls[0][0]())
        assert 'connected' in app.salesflo_label.get()
        assert not state['writes']
        assert set(json.loads(app.settings_path.read_text()))=={'company_file','config_file'}
    finally: root.destroy()

"""Synthetic compact templates using the observed column layout and rounding."""
import copy
from decimal import Decimal
from datetime import date
from html import escape
import json
from types import SimpleNamespace
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
import pytest

from salesflo_qb.batch import ADVANCE_TAX, BatchService
from salesflo_qb.domain import DataError, Details, Invoice, Line, SourceInvoice
from salesflo_qb.invoice_preview import build_preview
from salesflo_qb.posting import prepare_post
from salesflo_qb.quickbooks.transactions import parse_invoice
from salesflo_qb.salesflo.commercial import COMPACT_COLUMNS, COMPACT_TEMPLATE, parse_commercial, printed_total_matches
from test_invoice_preview import posting_response


@pytest.fixture
def compact_html():
    def row(values, attrs=''):
        return '<tr ' + attrs + '>' + ''.join('<td>' + escape(v) + '</td>' for v in values) + '</tr>'
    metadata = [('M/S :', 'Synthetic Store [ NTEST ]'), ('Invoice No # :', 'INV-COMPACT'),
                ('Date/Day :', '26 November 2026/Thursday'), ('N.T.N No:', 'Unavailable'),
                ('N.T.N No:', 'Unavailable')]
    products = [
        ['One', 'SKU00311', '-', '1', '-', '245.90', '245.90', '40.98', '204.92', '204.92'],
        ['Two', 'SKU00312', '-', '1', '-', '245.90', '245.90', '40.98', '204.92', '204.92'],
        ['Three', 'SKU00314', '-', '1', '-', '245.90', '245.90', '40.98', '204.92', '204.92'],
        ['Four', 'SKU00316', '-', '2', '-', '409.83', '819.66', '136.61', '683.05', '341.52'],
        ['Five', 'SKU00309', '-', '2', '-', '245.90', '491.80', '81.97', '409.83', '204.92']]
    footer = ['', 'Total', '-', '7', '-', '-', '2,049.16', '341.53', '1,708', '']
    return ('<table class="storeinfo">' + ''.join('<tr><th>' + k + '</th><td>' + v + '</td></tr>' for k, v in metadata)
            + '</table><table id="report"><tbody>' + row(COMPACT_COLUMNS)
            + ''.join(row(values) for values in products) + row(footer, 'id="footer"')
            + '<tr><td colspan="10"><table class="FreeProducts"><tbody><tr><th>Promotions Applied</th></tr>'
            + row(['Discount Summary', 'Amount']) + row(['Synthetic promo', '341.53'])
            + row(['Total Discount', '341.53']) + '</tbody></table></td></tr></tbody></table>'
            + '<table>' + row(['Gross Amount:', '2,049.16']) + row(['Total Discount:', '341.53'])
            + row(['Net Invoice Amount:', '1,708']) + row(['Special TO:', '0.00']) + '</table>')


@pytest.fixture
def compact_inputs(compact_html):
    source = SourceInvoice('https://synthetic.invalid', 'Synthetic Distributor', '123', 'INV-COMPACT',
                           'Synthetic Store', 'NTEST', '26 Nov 2026', '27 Nov 2026 12:32:00 PM',
                           '1707.63265028', 'Serviced', [], settlement_date='2026-11-27')
    specs = [('SKU00309', '2', '245.9', '409.8331694'), ('SKU00311', '1', '245.9', '204.9165847'),
             ('SKU00312', '1', '245.9', '204.9165847'), ('SKU00314', '1', '245.9', '204.9165847'),
             ('SKU00316', '2', '409.83', '683.04972678')]
    details = Details({'_invoice_number': 'INV-COMPACT', '_customer': 'Synthetic Store', '_total': source.amount_raw},
                      [Line(sku, sku, qty, rate, '0', rate, net) for sku, qty, rate, net in specs], '1707.64')
    def record(name, kind):
        return {'FullName': name, 'ListID': 'FAKE-' + name, 'IsActive': 'true', 'type': kind}
    qb = {'read_only': True, 'company_file': r'C:\Test\Compact.qbw', 'company': {'CompanyName': 'Synthetic'},
          'customers': [record('Synthetic Store', 'Customer')],
          'items': [record(sku, 'Service') for sku, *_ in specs] + [record('disc', 'Discount')],
          'invoices': [], 'preferences': {'AccountingPreferences': {'IsUsingAuditTrail': 'true'}}}
    kwargs = {'company_file': qb['company_file'], 'customer_name': 'Synthetic Store',
              'item_names': {sku: sku for sku, *_ in specs}, 'discount_name': 'disc', 'advance_tax_name': None}
    return Invoice(source, details), parse_commercial(compact_html), qb, kwargs


@pytest.fixture
def accumulated_inputs(compact_inputs, compact_html):
    invoice, _, qb, kwargs = copy.deepcopy(compact_inputs)
    specs = [('SKU00311', '245.90', '81.97', '409.83', '409.8331694', '204.92'),
             ('SKU00312', '245.90', '81.97', '409.83', '409.8331694', '204.92'),
             ('SKU00321', '409.83', '136.61', '683.05', '683.04972678', '341.52'),
             ('SKU00314', '245.90', '81.97', '409.83', '409.8331694', '204.92'),
             ('SKU00316', '409.83', '136.61', '683.05', '683.04972678', '341.52'),
             ('SKU00309', '245.90', '81.97', '409.83', '409.8331694', '204.92'),
             ('SKU00313', '245.90', '81.97', '409.83', '409.8331694', '204.92')]
    from decimal import Decimal
    soup = BeautifulSoup(compact_html, 'html.parser')
    rows = soup.select('table#report > tbody > tr')
    for row in rows[1:6]: row.decompose()
    footer = soup.select_one('#footer')
    for sku, rate, discount, net, exact_net, net_rate in specs:
        row = soup.new_tag('tr')
        values = [sku, sku, '-', '2', '-', rate, str(2*Decimal(rate)), discount, net, net_rate]
        for value in values:
            cell = soup.new_tag('td'); cell.string = value; row.append(cell)
        footer.insert_before(row)
    footer.find_all('td')[3].string = '14'
    html = str(soup).replace('2,049.16', '4,098.32').replace('341.53', '683.05').replace('1,708', '3,415')
    invoice.source.amount_raw = invoice.details.metadata['_total'] = '3415.26530056'
    invoice.details.footer_total_raw = '3415.25'
    invoice.details.lines = [Line(sku, sku, '2', rate, '0', rate, exact_net)
                             for sku, rate, _, _, exact_net, _ in specs]
    qb['items'] = [{'FullName': sku, 'ListID': 'FAKE-'+sku, 'IsActive': 'true', 'type': 'Inventory'}
                   for sku, *_ in specs] + [qb['items'][-1]]
    kwargs['item_names'] = {sku: sku for sku, *_ in specs}
    return (invoice, parse_commercial(html), qb, kwargs), html


def packet_preview(inputs):
    invoice, commercial, qb, kwargs = inputs
    preview = build_preview(invoice, commercial, qb, **kwargs)
    preview.update(source_invoice=invoice.to_dict(), existing_invoices=qb['invoices'], quickbooks_preferences=qb['preferences'])
    return preview


def rounded_preview(inputs, target):
    invoice, commercial, qb, kwargs = inputs
    commercial['settlement'] = {'amount': target}
    qb['items'].append(dict(FullName='Round', ListID='round', IsActive='true', type='OtherCharge'))
    kwargs['rounding_name'] = 'Round'
    return packet_preview(inputs)


def test_settlement_rounding_mapping_and_post(compact_inputs):
    from salesflo_qb.batch import required_codes, ROUNDING
    invoice, commercial, qb, kwargs = compact_inputs
    commercial['settlement'] = {'amount': '1707.63'}
    assert ('item', ROUNDING) not in required_codes(invoice, commercial)
    assert packet_preview(compact_inputs)['lines'][-1]['kind'] == 'discount'
    commercial['settlement']['amount'] = '1708'
    assert ('item', ROUNDING) in required_codes(invoice, commercial)
    with pytest.raises(DataError, match='Match customer/items'):
        packet_preview(compact_inputs)
    preview = rounded_preview(compact_inputs, '1708')
    packet = prepare_post(preview, '1708.00')
    line = ET.fromstring(packet['invoice_add']).findall('.//InvoiceLineAdd')[-1]
    assert line.findtext('ItemRef/ListID') == 'round'
    assert line.findtext('Amount') == line.findtext('Rate') == '0.37'
    preview['lines'][-1]['amount'] = '0.38'
    with pytest.raises(DataError, match='rounding'):
        prepare_post(preview, '1708.00')
    qb['items'][-1]['type'] = 'Inventory'
    with pytest.raises(DataError, match='Other Charge'):
        packet_preview(compact_inputs)


@pytest.mark.parametrize('amount', ['1707', '1709', '1707.631'])
def test_unexplained_settlement_is_blocked(compact_inputs, amount):
    with pytest.raises(DataError, match='cannot be explained'):
        rounded_preview(compact_inputs, amount)


def test_mapped_settlement_preview(compact_inputs, compact_html):
    from salesflo_qb.batch import DISCOUNT, ROUNDING, mapped_preview
    from salesflo_qb.cash import classify
    from salesflo_qb.salesflo.payments import Payment
    invoice, commercial, qb, _ = compact_inputs
    invoice.source.raw_cells = ['', '', '', 'LF123']
    assert classify(compact_html, invoice.source, commercial, Payment(Decimal('1708'), Decimal(0))) == 'Credit'
    names = {'NTEST': 'Synthetic Store', DISCOUNT: 'disc'}
    def mapping(company, invoice, kind, code):
        if code == ROUNDING and code not in names:
            return None
        return dict(list_id='FAKE-' + names.get(code, code), unit_conversion='')
    store = SimpleNamespace(mapping=mapping)
    with pytest.raises(DataError, match='Rounding adjustment'):
        mapped_preview(invoice, commercial, qb, store, qb['company_file'])
    names[ROUNDING] = 'Round'
    qb['items'].append(dict(FullName='Round', ListID='FAKE-Round', IsActive='true', type='OtherCharge'))
    preview = mapped_preview(invoice, commercial, qb, store, qb['company_file'])
    assert prepare_post(preview, '1708.00')['expected_total'] == '1708.00'


def test_daily_rounding_sums_verified_bills(compact_inputs, accumulated_inputs):
    from salesflo_qb import cash
    from salesflo_qb.batch import ReviewRow
    from salesflo_qb.salesflo.payments import Payment
    second = copy.deepcopy(accumulated_inputs[0])
    second[0].source.source_id = '124'
    parts = []
    members = []
    for inputs, target, adjustment in [(compact_inputs, '1708.00', '0.37'), (second, '3415.00', '-0.27')]:
        invoice = inputs[0]
        invoice.source.raw_cells = ['', '', '', 'LF' + invoice.source.source_id]
        preview = rounded_preview(inputs, target)
        assert prepare_post(preview, target)['expected_total'] == target
        assert preview['lines'][-1]['amount'] == adjustment
        parts.append(preview)
        members.append(ReviewRow(invoice.source, invoice=invoice, route='Cash',
                                 payment=Payment(Decimal(target), Decimal(target))))
    row = cash.group_row(members, 'cash', 'test')
    daily = cash.combine(row, parts)
    assert daily['calculated_total'] == '5123.00'
    assert [line['amount'] for line in daily['lines'] if line['kind'] == 'rounding'] == ['0.10']


def test_compact_template_normalizes_and_posts_calculated_total(compact_inputs):
    _, commercial, _, _ = compact_inputs
    assert commercial['template'] == COMPACT_TEMPLATE
    assert commercial['source_totals']['net amount'] == '1,708'
    assert commercial['totals']['net amount'] == '1707.63'
    report = packet_preview(compact_inputs)
    assert report['calculated_total'] == '1707.63'
    assert report['printed_total_difference'] == '0.37'
    assert report['dates']['report_order_date'] is None
    assert all(line['kind'] != 'advance_tax' for line in report['lines'])
    packet = prepare_post(report, '1707.63')
    assert packet['expected_total'] == '1707.63'
    assert len(ET.fromstring(packet['invoice_add']).findall('.//InvoiceLineAdd')) == 6


def test_accumulated_rounding_is_proven_without_changing_the_invoice_discount(accumulated_inputs):
    inputs, _ = accumulated_inputs
    report = packet_preview(inputs)
    assert report['calculated_total'] == '3415.27'
    assert report['detail_footer_raw'] == '3415.25'
    proof = report['rounding_verification']
    assert proof['precise_net_total'] == '3415.26530056'
    assert proof['displayed_line_discount_sum'] == '683.07'
    assert proof['invoice_discount'] == '683.05'
    assert proof['rounded_line_net_sum'] == '3415.25'
    assert report['lines'][-1]['amount'] == '-683.05'
    assert prepare_post(report, '3415.27')['expected_total'] == '3415.27'


@pytest.mark.parametrize('case', ['line_discount', 'line_net', 'invoice_discount', 'detail_footer', 'source_total'])
def test_accumulation_does_not_allow_unproven_mismatches(accumulated_inputs, case):
    inputs, _ = accumulated_inputs
    invoice, commercial, _, _ = inputs = copy.deepcopy(inputs)
    if case == 'line_discount': commercial['lines'][0]['total discount'] = '81.98'
    if case == 'line_net': commercial['lines'][0]['net amount'] = '409.84'
    if case == 'invoice_discount': commercial['totals']['total discount'] = '683.04'
    if case == 'detail_footer': invoice.details.footer_total_raw = '3415.26'
    if case == 'source_total': invoice.source.amount_raw = invoice.details.metadata['_total'] = '3415.27'
    with pytest.raises(DataError):
        packet_preview(inputs)


def test_posting_rechecks_rounding_instead_of_trusting_preview_evidence(accumulated_inputs):
    inputs, _ = accumulated_inputs
    report = packet_preview(inputs)
    report['source_invoice']['details']['footer_total_raw'] = '3415.26'
    with pytest.raises(DataError, match='rounded precise lines'):
        prepare_post(report, '3415.27')


@pytest.mark.parametrize('column,value', [('ctn', '1'), ('free units', '1'), ('pcs', '2'),
                                        ('sku code', 'UNKNOWN'), ('total discount', '999'),
                                        ('net amount', '210'), ('n.p per box', '999')])
def test_compact_unsupported_product_values_are_rejected(compact_html, column, value):
    soup = BeautifulSoup(compact_html, 'html.parser')
    soup.select('table#report > tbody > tr')[1].find_all('td')[COMPACT_COLUMNS.index(column)].string = value
    with pytest.raises(DataError):
        parse_commercial(str(soup))


@pytest.mark.parametrize('case', ['printed_total', 'special_to', 'unknown_header', 'duplicate_sku',
                                'missing_identity', 'missing_promo_total', 'bad_summary', 'bad_footer_qty'])
def test_compact_unknown_or_inconsistent_reports_fail_closed(compact_html, case):
    soup = BeautifulSoup(compact_html, 'html.parser')
    rows = soup.select('table#report > tbody > tr')
    if case == 'printed_total': soup.select_one('#footer').find_all('td')[8].string = '1,709'
    if case == 'special_to': soup.find(string='0.00').replace_with('1.00')
    if case == 'unknown_header': rows[0].find_all('td')[0].string = 'Unknown Product'
    if case == 'duplicate_sku': rows[2].find_all('td')[1].string = 'SKU00311'
    if case == 'missing_identity': soup.find(string='INV-COMPACT').replace_with('')
    if case == 'missing_promo_total': soup.select_one('.FreeProducts').find_all('tr')[-1].decompose()
    if case == 'bad_summary': soup.find_all('table')[-1].find_all('tr')[0].find_all('td')[1].string = '2,049.17'
    if case == 'bad_footer_qty': soup.select_one('#footer').find_all('td')[3].string = '8'
    with pytest.raises(DataError):
        parse_commercial(str(soup))


def test_compact_columns_are_matched_by_name(compact_html):
    soup = BeautifulSoup(compact_html, 'html.parser')
    for row in soup.select('table#report > tbody > tr'):
        cells = row.find_all('td', recursive=False)
        if len(cells) == 10:
            row.append(cells[0].extract())
    report = parse_commercial(str(soup))
    assert report['totals']['net amount'] == '1707.63'


@pytest.mark.parametrize('case', ['source_total', 'detail_total', 'quantity', 'tax', 'status', 'customer', 'printed_total'])
def test_compact_cross_view_or_posting_mismatches_are_blocked(compact_inputs, case):
    invoice, report, _, _ = inputs = copy.deepcopy(compact_inputs)
    if case == 'source_total': invoice.source.amount_raw = invoice.details.metadata['_total'] = '1708'
    if case == 'detail_total': invoice.details.footer_total_raw = '1707.65'
    if case == 'quantity': invoice.details.lines[0].quantity_raw = '3'
    if case == 'tax': invoice.details.lines[0].price_tax_raw = '1'
    if case == 'status': invoice.source.status = 'Cancelled'
    if case == 'customer': report['customer_code'] = 'OTHER'
    if case == 'printed_total': report['printed_net_amount_raw'] = '1,709'
    with pytest.raises(DataError):
        prepare_post(packet_preview(inputs), '1707.63')


def test_whole_rupee_rounding_is_limited_to_compact_template():
    from decimal import Decimal
    report = {'template': COMPACT_TEMPLATE, 'totals': {'net amount': '10.50'}, 'printed_net_amount_raw': '11'}
    assert printed_total_matches(report, Decimal('10.50'))
    assert not printed_total_matches(report, Decimal('10.49'))
    report.pop('template')
    assert not printed_total_matches(report, Decimal('10.50'))


def test_compact_preview_shows_original_printed_total(compact_inputs):
    from salesflo_qb.batch import ReviewRow
    from salesflo_qb.gui import App
    invoice, commercial, _, _ = compact_inputs
    row = ReviewRow(invoice.source, invoice=invoice, commercial=commercial, preview=packet_preview(compact_inputs))
    displayed = []
    details = SimpleNamespace(configure=lambda **kwargs: None, delete=lambda *args: None,
                              insert=lambda position, text: displayed.append(text))
    app = SimpleNamespace(focused_row=lambda: row, details=details)
    App.show_details(app)
    assert 'QuickBooks total: 1707.63' in displayed[-1]
    assert 'Salesflo printed total: 1,708' in displayed[-1]
    row.preview = None
    App.show_details(app)
    assert 'Printed total: 1,708' in displayed[-1]


@pytest.mark.parametrize('product_type', ['Service', 'Inventory'])
@pytest.mark.parametrize('scenario', ['original', 'accumulated'])
def test_compact_batch_import_and_duplicate_detection(compact_inputs, compact_html, accumulated_inputs, tmp_path, product_type, scenario):
    if scenario == 'accumulated':
        compact_inputs, compact_html = accumulated_inputs
    invoice, _, qb, _ = compact_inputs
    expected_total = compact_inputs[1]['totals']['net amount']
    for item in qb['items']:
        if item['type'] == 'Service':
            item['type'] = product_type
    writes = []
    source = invoice.source
    cells = [source.source_id, source.distributor, source.invoice_number, 'LF1', '', source.customer_name,
             source.customer_code, '', source.business_date, source.created_at, source.amount_raw, source.status]
    class Client:
        config = SimpleNamespace(origin=source.origin)
        def settlement_window(self, start, end): return {'LF1': '2026-11-27'}, start
        def list(self, page, rows):
            return json.dumps({'page': 1, 'total': 1, 'records': 1, 'rows': [{'id': source.source_id, 'cell': cells}]})
        def details(self, identity): return 'synthetic-detail'
        def invoice_report(self, identity): return compact_html
        def payment(self, source):
            from decimal import Decimal
            from salesflo_qb.salesflo.payments import Payment
            return Payment(Decimal(expected_total), Decimal(0))
        def close(self): pass
    service = BatchService('unused.json', qb['company_file'], review_db=tmp_path/'review.sqlite3',
                           posting_db=tmp_path/'posting.sqlite3', client_factory=Client,
                           inspector=lambda **kwargs: copy.deepcopy(qb))
    def writer(packet):
        writes.append(packet)
        response = posting_response(service.rows[0].preview, packet)
        qb['invoices'].append(parse_invoice(ET.fromstring(response['response']).find('.//InvoiceRet')))
        return response
    service.writer = writer
    # Keep this integration test focused on report normalization and posting;
    # the independent real-detail parser is exercised elsewhere.
    from unittest.mock import patch
    with patch('salesflo_qb.batch.parse_details', return_value=invoice.details):
        row = service.fetch(date(2026,11,27), date(2026,11,27))[0]
        choices = service.mapping_choices(row)
        assert ADVANCE_TAX not in [choice['code'] for choice in choices]
        values = {(choice['kind'], choice['code']): choice['records'][0]['ListID'] if choice['kind'] == 'customer'
                  else next(record['ListID'] for record in choice['records']
                            if record['FullName'] == ('disc' if choice['code'].startswith('@') else choice['code']))
                  for choice in choices}
        service.save_mappings(row, values)
        assert row.status == 'Ready'
        service.import_selected([row])
        assert row.status == 'Imported' and row.result['verified']
        assert writes[0]['expected_total'] == expected_total
        assert service.fetch(date(2026,11,27), date(2026,11,27))[0].status == 'Already imported'
        assert len(writes) == 1

"""Synthetic commercial invoice and cross-view checks; no real business captures."""
import copy
from html import escape
import json
from types import SimpleNamespace

import pytest

from salesflo_qb.domain import DataError, Details, Invoice, Line, SourceInvoice
from salesflo_qb.invoice_preview import build_preview, find_source, parse_item_names
from salesflo_qb.salesflo.commercial import COLUMNS, parse_commercial, report_decimal


@pytest.fixture
def commercial_html():
    def row(values, attributes=''):
        return '<tr ' + attributes + '>' + ''.join('<td>' + escape(v) + '</td>' for v in values) + '</tr>'
    identity = [('M/S :', 'Synthetic Store [ NTEST ]'), ('Invoice No # :', 'INV-TEST'),
                ('Date/Day :', '25 November 2026/Wednesday'), ('Order Date :', '24 November 2026/Tuesday'),
                ('Invoice Status :', 'Serviced')]
    product1 = ['0001 Product One', 'B1', 'H1', '24', '0', '2', '12', '10', '20.00', '5', '1',
                '2.00', '18.00', '0.00', '0.00', '18.00', '0.45', '18.45']
    product2 = ['0002 Product Two', 'B2', 'H2', '24', '0', '4', '12', '10', '40.00', '5', '2',
                '4.00', '36.00', '0.00', '0.00', '36.00', '0.90', '36.90']
    footer = ['2', '', '-', 'Total', '0', '-', '-', '-', '60.00', '-', '3.00', '6.00',
              '54.00', '0.00', '0.00', '54.00', '1.35', '55.36']
    meta = '<table class="storeinfo">' + ''.join('<tr><th>' + key + '</th><td>' + value + '</td></tr>' for key, value in identity) + '</table>'
    # Include rounded summary text that must never override the precise table footer.
    return (meta + '<table id="report">' + row(COLUMNS) + row(product1) + row(product2)
            + '<tr><td colspan="18"> </td></tr>' + row(footer, 'id="footer"') + '</table>'
            + '<table class="FreeProducts"><tr><th>Promotions Applied</th></tr>'
            + row(['Discount Summary', 'Total Discount']) + row(['Promo A', '3.00'])
            + row(['Promo B', '2.00']) + row(['Promo C', '1.00']) + row(['Total', '6.00'])
            + '</table><table><tr><td>Advance Tax:</td><td>1</td></tr></table>')


@pytest.fixture
def commercial_without_advance_tax(commercial_html):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(commercial_html, 'html.parser')
    for row in soup.select('table#report > tr'):
        cells = row.find_all(['td', 'th'], recursive=False)
        if len(cells) != 18:
            continue
        if row.get('id') == 'footer' or cells[0].get_text() != COLUMNS[0]:
            cells[17].string = cells[15].get_text()
        cells[16].decompose()
    return str(soup)


@pytest.fixture
def preview_inputs(commercial_html):
    source = SourceInvoice('https://synthetic.invalid', 'Synthetic Distributor', '123', 'INV-TEST',
                           'Synthetic Store', 'NTEST', '24 Nov 2026', '24 Nov 2026 08:39:27 PM',
                           '55.355', 'Serviced', [], settlement_date='2026-11-25')
    details = Details({'_invoice_number': 'INV-TEST', '_customer': 'Synthetic Store', '_total': '55.355'},
                      [Line('SKU00001', 'One', '2', '10', '0', '10', '18.45'),
                       Line('SKU00002', 'Two', '4', '10', '0', '10', '36.90')], '55.35')
    def record(name, kind):
        return {'FullName': name, 'ListID': 'FAKE-' + name, 'IsActive': 'true', 'type': kind}
    qb = {'read_only': True, 'company_file': r'C:\Test\Sandbox.qbw', 'company': {'CompanyName': 'Sandbox'},
          'customers': [record('Synthetic Store', 'Customer')],
          'items': [record('Product One', 'Service'), record('Product Two', 'Service'),
                    record('disc', 'Discount'), record('adv-tax', 'OtherCharge')]}
    kwargs = {'company_file': qb['company_file'], 'customer_name': 'Synthetic Store',
              'item_names': {'SKU00001': 'Product One', 'SKU00002': 'Product Two'},
              'discount_name': 'disc', 'advance_tax_name': 'adv-tax'}
    return Invoice(source, details), parse_commercial(commercial_html), qb, kwargs


def test_advance_tax_can_be_absent_without_requiring_a_qb_item(preview_inputs, commercial_without_advance_tax):
    from salesflo_qb.posting import prepare_post
    import xml.etree.ElementTree as ET
    invoice, _, qb, kwargs = copy.deepcopy(preview_inputs)
    commercial = parse_commercial(commercial_without_advance_tax)
    assert commercial['advance_tax']['column'] is None
    assert 'non atl 2.50%' not in commercial['totals']
    invoice.source.amount_raw = invoice.details.metadata['_total'] = invoice.details.footer_total_raw = '54.00'
    invoice.details.lines[0].total_raw = '18.00'
    invoice.details.lines[1].total_raw = '36.00'
    qb['items'] = [item for item in qb['items'] if item['FullName'] != 'adv-tax']
    kwargs['advance_tax_name'] = None
    report = build_preview(invoice, commercial, qb, **kwargs)
    assert report['calculated_total'] == '54.00'
    assert [line['kind'] for line in report['lines']] == ['product', 'product', 'discount']
    assert report['advance_tax']['amount'] == '0'
    assert not any(issue['code'] == 'advance_tax_rate_difference' for issue in report['issues'])
    report['source_invoice'] = invoice.to_dict()
    report['quickbooks_preferences'] = {'AccountingPreferences': {'IsUsingAuditTrail': 'true'}}
    packet = prepare_post(report, '54.00')
    assert len(ET.fromstring(packet['invoice_add']).findall('.//InvoiceLineAdd')) == 3
    # Removing the tax column must not hide an unreconciled total.
    commercial['totals']['net amount'] = '55.35'
    report = build_preview(invoice, commercial, qb, **kwargs)
    report['source_invoice'] = invoice.to_dict()
    report['quickbooks_preferences'] = {'AccountingPreferences': {'IsUsingAuditTrail': 'true'}}
    with pytest.raises(DataError):
        prepare_post(report, '54.00')


def test_taxed_invoice_still_requires_advance_tax_mapping(preview_inputs):
    invoice, commercial, qb, kwargs = copy.deepcopy(preview_inputs)
    kwargs['advance_tax_name'] = None
    with pytest.raises(DataError, match='advance-tax item'):
        build_preview(invoice, commercial, qb, **kwargs)


def test_parse_precise_footer_and_promotion_breakdown(commercial_html):
    report = parse_commercial(commercial_html)
    assert report['invoice_number'] == 'INV-TEST'
    assert report['customer_code'] == 'NTEST'
    assert report['totals']['non atl 2.50%'] == '1.35'
    assert [p['amount_raw'] for p in report['promotions']] == ['3.00', '2.00', '1.00']
    assert str(report_decimal('36,815.76')) == '36815.76'
    with pytest.raises(DataError):
        report_decimal('36,81.76')


@pytest.mark.parametrize('change', [
    lambda html: html.replace('non atl 2.50%', 'non atl 3.50%'),
    lambda html: html.replace('id="footer"', 'id="other"'),
    lambda html: html.replace('Invoice No # :', 'Unknown :'),
    lambda html: html.replace('>20.00<', '>malformed<'),
    lambda html: html.replace('>INV-TEST<', '><'),
])
def test_changed_or_incomplete_report_is_rejected(commercial_html, change):
    with pytest.raises(DataError):
        parse_commercial(change(commercial_html))


def test_preview_joins_by_code_not_row_order_and_never_balances(preview_inputs):
    invoice, commercial, qb, kwargs = preview_inputs
    commercial['lines'].reverse()
    report = build_preview(invoice, commercial, qb, **kwargs)
    assert report['calculated_total'] == '55.35'
    assert report['printed_total_difference'] == '0.01'
    assert report['detail_footer_raw'] == '55.35'
    assert [line['amount'] for line in report['lines']] == ['20', '40', '-6.00', '1.35']
    assert not report['real_post_ready'] and report['read_only']
    assert report['dates']['posting_date'] == '2026-11-25'
    assert 'printed_total_difference' in {i['code'] for i in report['issues']}
    assert 'InvoiceAdd' not in json.dumps(report)


@pytest.mark.parametrize('case', ['company', 'customer', 'identity', 'price', 'missing_item', 'inactive', 'wrong_type', 'sku'])
def test_cross_view_and_quickbooks_mismatches_fail_closed(preview_inputs, case):
    invoice, commercial, qb, kwargs = copy.deepcopy(preview_inputs)
    if case == 'company': kwargs['company_file'] = r'C:\Other.qbw'
    if case == 'customer': kwargs['customer_name'] = 'Not mapped'
    if case == 'identity': commercial['customer_code'] = 'OTHER'
    if case == 'price': commercial['lines'][0]['gross amount'] = '999'
    if case == 'missing_item': kwargs['item_names'].pop('SKU00001')
    if case == 'inactive': qb['items'][0]['IsActive'] = 'false'
    if case == 'wrong_type': qb['items'][-1]['type'] = 'Discount'
    if case == 'sku': commercial['lines'][0]['product code/description'] = '9999 Other'
    with pytest.raises(DataError):
        build_preview(invoice, commercial, qb, **kwargs)


def test_explicit_mapping_pairs_do_not_allow_duplicates():
    assert parse_item_names(['SKU00001=Product One']) == {'SKU00001': 'Product One'}
    for values in (['missing-separator'], ['SKU00001='], ['SKU00001=A', 'SKU00001=B']):
        with pytest.raises(DataError): parse_item_names(values)


def test_discovery_limits_and_ambiguity(list_text):
    base = json.loads(list_text)['rows'][0]
    base['cell'][11] = 'Serviced'
    def page(rows, total=1, records=None):
        return json.dumps({'page': '1', 'total': total, 'records': len(rows) if records is None else records, 'rows': rows})
    class Client:
        config = SimpleNamespace(origin='https://synthetic.invalid')
        def list(self, number, rows): return self.body
    client = Client()
    client.body = page([base])
    source, hashes = find_source(client, base['cell'][2])
    assert source.source_id == base['id'] and len(hashes) == 1
    client.body = page([base], total=20)
    with pytest.raises(DataError, match='limit'): find_source(client, base['cell'][2])
    other = copy.deepcopy(base)
    other['id'] = '9999999'
    other['cell'][0] = '9999999'
    client.body = page([base, other])
    with pytest.raises(DataError, match='exactly one'): find_source(client, base['cell'][2])


def test_promotion_rounding_is_flagged_without_changing_footer(preview_inputs):
    invoice, commercial, qb, kwargs = preview_inputs
    commercial['promotions'][0]['amount_raw'] = '3.01'
    report = build_preview(invoice, commercial, qb, **kwargs)
    assert report['lines'][-2]['amount'] == '-6.00'
    assert report['calculated_total'] == '55.35'
    assert 'promotion_total_difference' in {i['code'] for i in report['issues']}


def test_live_cli_uses_both_views_and_does_not_open_database(
        preview_inputs, commercial_html, list_text, tmp_path, monkeypatch, capsys):
    from salesflo_qb import cli
    from salesflo_qb.quickbooks import inspect
    invoice, commercial, qb, kwargs = preview_inputs
    listing = json.loads(list_text)
    listing.update(page=1, total=1, records=1)
    listing['rows'] = listing['rows'][:1]
    cells = listing['rows'][0]['cell']
    listing['rows'][0]['id'] = cells[0] = '123'
    cells[2], cells[5], cells[6], cells[10], cells[11] = 'INV-TEST', 'Synthetic Store', 'NTEST', '55.355', 'Serviced'
    listing_text = json.dumps(listing)
    meta = ''.join(f'<div><span class="FieldTitle">{label}</span><span class="FieldValue">{value}</span></div>'
                   for label, value in [('Invoice Number:', 'INV-TEST'), ('Store Name:', 'Synthetic Store'),
                                        ('Invoice Total With Tax:', '55.355')])
    headers = ['S#', 'SKU', 'Units', 'Item Price Exclude Tax', 'Item Price Tax', 'Item Price With Tax', 'Total']
    table_row = lambda values: '<tr>' + ''.join('<td>' + value + '</td>' for value in values) + '</tr>'
    detail = (meta + '<table>' + table_row(headers)
              + table_row(['1', 'Product One [SKU00001]', '2', '10', '0', '10', '18.45'])
              + table_row(['2', 'Product Two [SKU00002]', '4', '10', '0', '10', '36.90'])
              + '</table><div id="divGrandTotal">55.35</div>')
    calls = []
    class Client:
        def __init__(self, config): self.config = config
        def list(self, page, rows): calls.append('list'); return listing_text
        def settlement_dates(self): return {cells[3]: '2026-11-25'}
        def details(self, identity): assert identity == '123'; calls.append('details'); return detail
        def invoice_report(self, identity): assert identity == '123'; calls.append('report'); return commercial_html
        def close(self): calls.append('close')
    def forbidden_store(*args, **kwargs): pytest.fail('Preview opened the database')
    monkeypatch.setattr(cli, 'Client', Client)
    monkeypatch.setattr(cli, 'Store', forbidden_store)
    monkeypatch.setattr(cli.Config, 'read', lambda path: SimpleNamespace(origin='https://synthetic.invalid'))
    monkeypatch.setattr(inspect, 'inspect_quickbooks', lambda customers, items: qb)
    db = tmp_path / 'must-not-exist.sqlite3'
    args = ['--db', str(db), 'invoice-preview', '--config', 'unused.json', '--invoice-number', 'INV-TEST',
            '--company-file', kwargs['company_file'], '--customer', kwargs['customer_name'],
            '--item', 'SKU00001=Product One', '--item', 'SKU00002=Product Two',
            '--discount-item', 'disc', '--advance-tax-item', 'adv-tax']
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['calculated_total'] == '55.35' and not report['real_post_ready']
    assert calls == ['list', 'details', 'report', 'close']
    assert not list(tmp_path.iterdir())


@pytest.fixture
def posting_report(preview_inputs):
    invoice, commercial, qb, kwargs = preview_inputs
    report = build_preview(invoice, commercial, qb, **kwargs)
    report['source_invoice'] = invoice.to_dict()
    report['existing_invoices'] = []
    report['quickbooks_preferences'] = {'AccountingPreferences': {'IsUsingAuditTrail': 'true'}}
    return report


def posting_response(report, packet, *, total=None, status='0'):
    import xml.etree.ElementTree as ET
    root = ET.Element('QBXML')
    response = ET.SubElement(ET.SubElement(root, 'QBXMLMsgsRs'), 'InvoiceAddRs', statusCode=status)
    record = ET.SubElement(response, 'InvoiceRet')
    fields = {'TxnID': 'FAKE-REAL-TXN-1', 'EditSequence': 'EDIT-1', 'TxnDate': packet['posting_date'],
              'RefNumber': '42', 'Subtotal': total or report['calculated_total'], 'SalesTaxTotal': '0.00',
              'Memo': packet['memo'], 'Other': packet['invoice_number']}
    for key, value in fields.items(): ET.SubElement(record, key).text = value
    ET.SubElement(ET.SubElement(record, 'CustomerRef'), 'ListID').text = packet['customer_id']
    for line in report['lines']:
        node = ET.SubElement(record, 'InvoiceLineRet')
        ET.SubElement(ET.SubElement(node, 'ItemRef'), 'ListID').text = line['quickbooks_item']['ListID']
        ET.SubElement(node, 'Amount').text = line['amount']
        if line['kind'] == 'product':
            ET.SubElement(node, 'Quantity').text = line['quantity']
            ET.SubElement(node, 'Rate').text = line['rate']
    return {'result': 'response', 'response': ET.tostring(root, encoding='unicode')}


@pytest.mark.parametrize('daily_cash', [False, True])
def test_invoice_xml_formats_amounts_without_changing_rates(posting_report, daily_cash):
    import xml.etree.ElementTree as ET
    from salesflo_qb.quickbooks.transactions import invoice_add_xml

    if daily_cash:
        posting_report['cash_fingerprint'] = 'synthetic'
        posting_report['invoice_number'] = 'CASH-2026-11-25'
    lines = posting_report['lines']
    for line, raw in zip(lines, ['6608', '708', '-6.5', '1.350'], strict=True):
        line['amount'] = raw
    lines[0]['rate'] = '3.125'
    xml, _ = invoice_add_xml(posting_report, '2026-11-25')
    items = ET.fromstring(xml).findall('.//InvoiceLineAdd')
    assert [item.findtext('Amount') for item in items] == ['6608.00', '708.00', '-6.50', '1.35']
    assert items[0].findtext('Rate') == '3.125'
    lines[0]['amount'] = '6608.001'
    with pytest.raises(DataError, match='requires rounding'):
        invoice_add_xml(posting_report, '2026-11-25')


def test_invoice_add_and_durable_idempotent_post(posting_report, store):
    import xml.etree.ElementTree as ET
    from salesflo_qb.posting import company_key, post_once, prepare_post
    from salesflo_qb.quickbooks.transactions import parse_invoice
    packet = prepare_post(posting_report, '55.35')
    add = ET.fromstring(packet['invoice_add']).find('./QBXMLMsgsRq/InvoiceAddRq/InvoiceAdd')
    assert add.findtext('Other') == 'INV-TEST'
    assert add.find('RefNumber') is None
    assert len(add.findall('InvoiceLineAdd')) == 4
    calls = []
    def writer(request):
        state = store.state(company_key(packet['company_file']), posting_report['source_key'])
        assert state['state'] == 'posting'
        assert json.loads(state['mapping_versions'])['posting_packet'] == packet
        calls.append(request)
        return posting_response(posting_report, packet)
    result = post_once(posting_report, packet, store, writer=writer)
    assert result['result'] == 'imported' and result['verified']
    posting_report['existing_invoices'] = [parse_invoice(ET.fromstring(posting_response(posting_report, packet)['response']).find('.//InvoiceRet'))]
    assert post_once(posting_report, packet, store, writer=writer)['result'] == 'already_imported'
    assert len(calls) == 1


def test_lost_response_reconciles_without_a_second_write(posting_report, store):
    import xml.etree.ElementTree as ET
    from salesflo_qb.posting import company_key, post_once, prepare_post
    from salesflo_qb.quickbooks.transactions import parse_invoice
    packet = prepare_post(posting_report, '55.35')
    def lost(request): return {'result': 'error', 'write_started': True, 'stage': 'lost response'}
    with pytest.raises(DataError, match='outcome_unknown'):
        post_once(posting_report, packet, store, writer=lost)
    def forbidden(request): pytest.fail('Retried an uncertain write')
    with pytest.raises(DataError, match='unknown'):
        post_once(posting_report, packet, store, writer=forbidden)
    posting_report['existing_invoices'] = [parse_invoice(ET.fromstring(posting_response(posting_report, packet)['response']).find('.//InvoiceRet'))]
    assert post_once(posting_report, packet, store, writer=forbidden)['result'] == 'reconciled_existing'
    assert store.state(company_key(packet['company_file']), posting_report['source_key'])['state'] == 'imported'


def test_manual_duplicate_blocks_creation(posting_report, store):
    import xml.etree.ElementTree as ET
    from salesflo_qb.posting import post_once, prepare_post
    from salesflo_qb.quickbooks.transactions import parse_invoice
    packet = prepare_post(posting_report, '55.35')
    existing = parse_invoice(ET.fromstring(posting_response(posting_report, packet)['response']).find('.//InvoiceRet'))
    existing.update(memo='', source_reference='', ref_number='1')
    posting_report['existing_invoices'] = [existing]
    with pytest.raises(DataError, match='duplicate'):
        post_once(posting_report, packet, store, writer=lambda p: pytest.fail('Created a duplicate'))


@pytest.mark.parametrize('case', ['amount', 'tax', 'rounding', 'InventoryAssembly', 'OtherCharge', 'Closed', 'Open', 'Cancelled', 'Draft'])
def test_posting_gates_are_enforced(posting_report, case):
    from salesflo_qb.posting import prepare_post
    expected = '55.35'
    if case == 'amount': expected = '55.36'
    if case == 'tax': posting_report['quickbooks_preferences']['SalesTaxPreferences'] = {}
    if case == 'rounding': posting_report['commercial_report']['totals']['net amount'] = '55.40'
    if case in ('InventoryAssembly', 'OtherCharge'):
        posting_report['lines'][0]['quickbooks_item']['type'] = case
    if case in ('Closed', 'Open', 'Cancelled', 'Draft'):
        posting_report['source_invoice']['source']['status'] = case
    with pytest.raises(DataError): prepare_post(posting_report, expected)


@pytest.mark.parametrize('response,expected_state', [
    ({'result':'error','write_started':False,'stage':'BeginSession'}, 'failed'),
    ({'result':'duplicate'}, 'failed'),
    ({'result':'response','response':'<bad'}, 'outcome_unknown'),
    ({'result':'response','response':'<QBXML><QBXMLMsgsRs><InvoiceAddRs statusCode="3140"/></QBXMLMsgsRs></QBXML>'}, 'failed')])
def test_failed_and_uncertain_writes_are_distinguished(posting_report, store, response, expected_state):
    from salesflo_qb.posting import company_key, post_once, prepare_post
    packet = prepare_post(posting_report, '55.35')
    with pytest.raises(DataError): post_once(posting_report, packet, store, writer=lambda p: response)
    assert store.state(company_key(packet['company_file']), posting_report['source_key'])['state'] == expected_state


def test_unexpected_created_total_keeps_txnid_and_blocks_retry(posting_report, store):
    from salesflo_qb.posting import company_key, post_once, prepare_post
    packet = prepare_post(posting_report, '55.35')
    result = post_once(posting_report, packet, store, writer=lambda p: posting_response(posting_report, packet, total='56.35'))
    assert result['result'] == 'imported_needs_review'
    assert store.state(company_key(packet['company_file']), posting_report['source_key'])['txn_id'] == 'FAKE-REAL-TXN-1'
    with pytest.raises(DataError, match='missing or changed'):
        post_once(posting_report, packet, store, writer=lambda p: pytest.fail('Retried created invoice'))


@pytest.mark.parametrize('output,started', [(b'', False), (b'{"event":"invoice_add_start"}\n', True)])
def test_authorization_timeout_is_distinct_from_uncertain_write(monkeypatch, output, started):
    from salesflo_qb import posting
    import subprocess
    monkeypatch.setattr(posting.os, 'name', 'nt')
    def timeout(*args, **kwargs): raise subprocess.TimeoutExpired('powershell', 180, output=output)
    monkeypatch.setattr(posting.subprocess, 'run', timeout)
    assert posting.desktop_write_once({})['write_started'] is started


@pytest.mark.parametrize('header,category,rate', [
    ('atl 0.50%', 'ATL', '0.50'), ('atl 0.5%', 'ATL', '0.50'),
    ('non atl 2.50%', 'Non-ATL', '2.50'), ('non-atl 2.5%', 'Non-ATL', '2.50')])
def test_invoice_tax_category_and_rate_are_read_from_header(commercial_html, header, category, rate):
    report=parse_commercial(commercial_html.replace('non atl 2.50%',header))
    assert report['advance_tax']=={'column':header,'category':category,'rate_percent':rate}
    assert report['totals'][header]=='1.35'  # Never silently recalculate a source amount.


@pytest.mark.parametrize('header', ['atl 2.50%', 'non atl 0.50%', 'atl 1.00%', 'exempt 0%'])
def test_unknown_or_mismatched_filer_rates_require_review(commercial_html,header):
    with pytest.raises(DataError):
        parse_commercial(commercial_html.replace('non atl 2.50%',header))


def test_atl_preview_and_posting_use_source_amount_and_label(preview_inputs,commercial_html):
    from salesflo_qb.posting import prepare_post
    import xml.etree.ElementTree as ET
    invoice,_,qb,kwargs=copy.deepcopy(preview_inputs)
    html=(commercial_html.replace('non atl 2.50%','atl 0.50%')
          .replace('>0.45<','>0.09<').replace('>0.90<','>0.18<').replace('>1.35<','>0.27<')
          .replace('>18.45<','>18.09<').replace('>36.90<','>36.18<').replace('>55.36<','>54.28<'))
    commercial=parse_commercial(html)
    invoice.source.amount_raw=invoice.details.metadata['_total']='54.275'
    invoice.details.footer_total_raw='54.28'
    invoice.details.lines[0].total_raw='18.09'
    invoice.details.lines[1].total_raw='36.18'
    report=build_preview(invoice,commercial,qb,**kwargs)
    assert report['advance_tax']['category']=='ATL'
    assert report['advance_tax']['rate_percent']=='0.50'
    assert report['lines'][-1]['amount']=='0.27'
    assert report['calculated_total']=='54.27'
    assert any(i['code']=='detail_footer_difference' for i in report['issues'])
    report.update(source_invoice=invoice.to_dict(),quickbooks_preferences={'AccountingPreferences':{'IsUsingAuditTrail':'true'}})
    packet=prepare_post(report,'54.27')
    tax_line=ET.fromstring(packet['invoice_add']).findall('.//InvoiceLineAdd')[-1]
    assert tax_line.findtext('Amount')=='0.27'
    assert tax_line.findtext('Desc')=='Advance tax (ATL 0.50%)'


def test_source_tax_amount_inconsistent_with_stated_rate_blocks_posting(preview_inputs):
    from salesflo_qb.posting import prepare_post
    invoice,commercial,qb,kwargs=copy.deepcopy(preview_inputs)
    commercial['totals']['invoice amount']='100.00'
    report=build_preview(invoice,commercial,qb,**kwargs)
    assert any(i['code']=='advance_tax_rate_difference' for i in report['issues'])
    report.update(source_invoice=invoice.to_dict(),quickbooks_preferences={'AccountingPreferences':{'IsUsingAuditTrail':'true'}})
    with pytest.raises(DataError,match='accounting discrepancy'):
        prepare_post(report,'55.35')


@pytest.mark.parametrize('footer,allowed',[('55.36',True),('55.37',False)])
def test_detail_footer_rounding_policy_is_consistent_with_printed_total(preview_inputs,footer,allowed):
    from salesflo_qb.posting import prepare_post
    invoice,commercial,qb,kwargs=copy.deepcopy(preview_inputs)
    invoice.details.footer_total_raw=footer
    report=build_preview(invoice,commercial,qb,**kwargs)
    report.update(source_invoice=invoice.to_dict(),quickbooks_preferences={'AccountingPreferences':{'IsUsingAuditTrail':'true'}})
    if allowed:
        assert prepare_post(report,'55.35')['expected_total']=='55.35'
    else:
        with pytest.raises(DataError,match='one paisa'): prepare_post(report,'55.35')


@pytest.fixture
def sap_cash_memo_html():
    from salesflo_qb.salesflo.commercial_sap import SAP_COLUMNS

    def row(values):
        return '<tr>' + ''.join(f'<td>{value}</td>' for value in values) + '</tr>'

    html = (
        '<table class="storeinfo">'
        + row(('Cash Memo / Invoice No:', 'INV-TEST'))
        + row(('Customer Code:', 'NTEST'))
        + row(('Store Name / Owner Name:', 'Synthetic Store'))
        + row(('Invoice Date:', '24 November 2026'))
        + '</table><table id="report">'
        + row(SAP_COLUMNS)
        + row(('1', 'FG001', 'SKU00001', 'One', '60 ML', '2', '10.00', '0.64', '0.91', '1.55', '18.45'))
        + row(('2', 'FG002', 'SKU00002', 'Two', '75 ML', '4', '10.00', '0', '3.10', '3.10', '36.90'))
        + '<tr id="footer"><td colspan="5">Total</td><td>6</td><td>20.00</td><td>0.64</td>'
          '<td>4.00</td><td>4.64</td><td>55.36</td></tr>'
          '<tr><td><table><tr><td colspan="6">Promotion Applied</td></tr>'
        + row(('Promotion Column/Type', 'Promotion Groups', 'Promotion Description',
               'Discount %', 'Discount Amount', 'Total Applied'))
        + '<tr><td rowspan="2">Trade Offer</td><td rowspan="2">Trade Offer</td>'
          '<td>Scheme</td><td></td><td>0.64</td><td>0.64</td><tr></tr></tr>'
          '<tr><td rowspan="2">Other Discount</td><td>Group</td>'
          '<td>Discount</td><td></td><td></td><td>4.00</td><tr></tr></tr>'
        + row(('Total', '', '', '', '', '4.64'))
        + '</table></td><td><table>'
        + row(('Gross Payable Amount:', '55.36'))
        + row(('Advance C.A:', '0'))
        + row(('Net Payable Amount:', '55.36'))
        + '</table></td></tr></table>'
    )
    return html


def test_sap_cash_memo_reconciles_independently_rounded_footer(preview_inputs, sap_cash_memo_html):
    from salesflo_qb.posting import prepare_post

    html = sap_cash_memo_html
    invoice, _, qb, kwargs = preview_inputs
    commercial = parse_commercial(html)
    assert commercial['totals']['gross amount'] == '60.00'
    assert commercial['source_totals']['trade price'] == '20.00'
    assert commercial['promotions'] == [
        {'description': 'Scheme', 'amount_raw': '0.64'},
        {'description': 'Discount', 'amount_raw': '4.00'},
    ]
    preview = build_preview(invoice, commercial, qb, **kwargs)
    assert preview['calculated_total'] == '55.36'
    preview.update(source_invoice=invoice.to_dict(), quickbooks_preferences={'AccountingPreferences': {}})
    assert prepare_post(preview, '55.36')['expected_total'] == '55.36'
    with pytest.raises(DataError, match='line/footer discrepancy'):
        parse_commercial(html.replace('<td>20.00</td>', '<td>60.00</td>'))


def test_sap_one_paisa_line_rounding_preserves_discount_and_total(preview_inputs, sap_cash_memo_html):
    from salesflo_qb.posting import prepare_post

    html = sap_cash_memo_html.replace('>18.45<', '>18.46<')
    commercial = parse_commercial(html)
    invoice, _, qb, kwargs = copy.deepcopy(preview_inputs)
    invoice.details.lines[0].total_raw = '18.46'
    preview = build_preview(invoice, commercial, qb, **kwargs)
    assert [row['amount'] for row in preview['lines'] if row['kind'] == 'discount'] == ['-4.64']
    assert preview['calculated_total'] == '55.36'
    preview.update(source_invoice=invoice.to_dict(), quickbooks_preferences={'AccountingPreferences': {}})
    assert prepare_post(preview, '55.36')['expected_total'] == '55.36'
    invoice.details.lines[0].total_raw = '18.43'
    with pytest.raises(DataError, match=r'SKU00001 net mismatch.*difference 0\.03'):
        build_preview(invoice, commercial, qb, **kwargs)


def test_sap_one_paisa_discount_rounding(sap_cash_memo_html):
    html = sap_cash_memo_html.replace('>1.55<', '>1.54<')
    assert parse_commercial(html)['totals']['total discount'] == '4.64'


@pytest.mark.parametrize('old,new,error', [
    ('>18.45<', '>18.47<', r'SKU00001 net mismatch.*18\.45.*18\.47.*difference 0\.02'),
    ('>18.45<', '>18.43<', r'SKU00001 net mismatch.*difference 0\.02'),
    ('>1.55<', '>1.53<', r'SKU00001 discount mismatch.*difference 0\.02'),
    ('>1.55</td><td>18.45<', '>1.54</td><td>18.47<', 'SKU00001 net after scheme'),
    ('>55.36<', '>55.35<', 'footer amounts do not reconcile'),
    ('>2</td><td>10.00<', '>2.5</td><td>10.00<', 'SKU00001 requires a positive whole quantity'),
])
def test_sap_rejects_unexplained_rounding(sap_cash_memo_html, old, new, error):
    with pytest.raises(DataError, match=error):
        parse_commercial(sap_cash_memo_html.replace(old, new))


def test_sap_cumulative_discount_requires_printed_percentage_and_exact_footer(sap_cash_memo_html, preview_inputs):
    from salesflo_qb.posting import prepare_post
    from salesflo_qb.salesflo.commercial_sap import SAP_COLUMNS

    # Four independently rounded 5% discounts of 0.505 display as 2.04,
    # while the invoice-level promotion is 5% of 40.40 = 2.02.
    nets = ('9.59', '9.60', '9.59', '9.60')
    def row(values):
        return '<tr>' + ''.join(f'<td>{v}</td>' for v in values) + '</tr>'
    html = sap_cash_memo_html.split('<table id="report">')[0] + '<table id="report">' + row(SAP_COLUMNS)
    for i, net in enumerate(nets, 1):
        html += row((i, f'FG{i}', f'SKU0000{i}', 'Product', '75 ML', '1', '10.10', '0', '0.51', '0.51', net))
    html += ('<tr id="footer"><td colspan="5">Total</td><td>4</td><td>40.40</td><td>0</td>'
             '<td>2.02</td><td>2.02</td><td>38.38</td></tr>'
             '<tr><td><table><tr><td colspan="6">Promotion Applied</td></tr>'
             + row(('Promotion Column/Type', 'Promotion Groups', 'Promotion Description',
                    'Discount %', 'Discount Amount', 'Total Applied'))
             + row(('Other Discount', 'Group', 'Store discount', '5%', '', '2.02'))
             + row(('Total', '', '', '', '', '2.02')) + '</table></td><td><table>'
             + row(('Gross Payable Amount:', '38.38')) + row(('Advance C.A:', '0'))
             + row(('Net Payable Amount:', '38.38')) + '</table></td></tr></table>')
    report = parse_commercial(html)
    invoice, _, qb, kwargs = copy.deepcopy(preview_inputs)
    invoice.source.amount_raw = invoice.details.metadata['_total'] = invoice.details.footer_total_raw = '38.38'
    invoice.details.lines = [Line(f'SKU0000{i}', 'Product', '1', '10.10', '0', '10.10', n)
                             for i, n in enumerate(nets, 1)]
    for line in invoice.details.lines:
        qb['items'].append(dict(FullName=line.sku, ListID=line.sku, type='Inventory', IsActive='true'))
        kwargs['item_names'][line.sku] = line.sku
    preview = build_preview(invoice, report, qb, **kwargs)
    preview.update(source_invoice=invoice.to_dict(), quickbooks_preferences={'AccountingPreferences': {}})
    assert prepare_post(preview, '38.38')['expected_total'] == '38.38'
    assert preview['lines'][-1]['amount'] == '-2.02'
    report['other_discount_rate'] = '4'
    with pytest.raises(DataError, match='discrepancy'):
        prepare_post(preview, '38.38')
    for rate in ('', '4%', '5.02%'):
        with pytest.raises(DataError, match='line/footer discrepancy'):
            parse_commercial(html.replace('>5%<', f'>{rate}<'))


def test_sap_discounts_with_separate_groups(sap_cash_memo_html):
    html = sap_cash_memo_html.replace(
        '<td>Discount</td><td></td><td></td><td>4.00</td>',
        '<td>First</td><td>4%</td><td></td><td>1.00</td><tr></tr>'
        '<td>Second group</td><td>Second</td><td>7%</td><td></td><td>3.00</td>'
    ).replace('rowspan="2">Other Discount', 'rowspan="4">Other Discount')
    assert parse_commercial(html)['promotions'][-2:] == [
        {'description': 'First', 'amount_raw': '1.00'}, {'description': 'Second', 'amount_raw': '3.00'}]
    with pytest.raises(DataError, match='promotions do not reconcile'):
        parse_commercial(html.replace('>3.00<', '>3.01<'))
    with pytest.raises(DataError, match='Invalid SAP cash memo promotion row'):
        parse_commercial(html.replace('<td>Second group</td>', ''))


@pytest.mark.parametrize('second_description,second_amount,error', [
    ('Second scheme', '0.44', None),
    ('', '0.44', 'Invalid SAP cash memo promotion row'),
    ('Second scheme', '-0.44', 'Invalid SAP cash memo promotion row'),
    ('Second scheme', '0.45', 'promotions do not reconcile'),
])
def test_sap_grouped_promotions(sap_cash_memo_html, second_description, second_amount, error):
    # Match Salesflo's merged group cells and stray empty <tr> tags, with
    # multiple four-cell promotion blocks attached to the same parent row.
    html = sap_cash_memo_html.replace(
        '<td>Scheme</td><td></td><td>0.64</td><td>0.64</td>',
        '<td>First scheme</td><td></td><td>0.20</td><td>0.20</td><tr></tr>'
        f'<td>{second_description}</td><td></td><td>0.44</td><td>{second_amount}</td>',
    ).replace('rowspan="2">Trade Offer', 'rowspan="4">Trade Offer')
    if error:
        with pytest.raises(DataError, match=error):
            parse_commercial(html)
    else:
        report = parse_commercial(html)
        assert report['promotions'] == [
            {'description': 'First scheme', 'amount_raw': '0.20'},
            {'description': 'Second scheme', 'amount_raw': '0.44'},
            {'description': 'Discount', 'amount_raw': '4.00'},
        ]
        assert report['promotion_total_raw'] == '4.64'


@pytest.mark.parametrize('group_cells', [
    '<td>Trade Offer</td><td>Trade Offer</td>',
    '<td rowspan="4">Trade Offer</td><td>Trade Offer</td>',
    '<td rowspan="0">Trade Offer</td><td rowspan="4">Trade Offer</td>',
])
def test_sap_rejects_combined_promotions_without_merged_groups(sap_cash_memo_html, group_cells):
    html = sap_cash_memo_html.replace(
        '<td rowspan="2">Trade Offer</td><td rowspan="2">Trade Offer</td>', group_cells,
    ).replace(
        '<td>Scheme</td><td></td><td>0.64</td><td>0.64</td>',
        '<td>First</td><td></td><td>0.20</td><td>0.20</td><tr></tr>'
        '<td>Second</td><td></td><td>0.44</td><td>0.44</td>',
    )
    with pytest.raises(DataError, match='Invalid SAP cash memo promotion row'):
        parse_commercial(html)


def test_sap_rejects_incomplete_grouped_promotion(sap_cash_memo_html):
    html = sap_cash_memo_html.replace(
        '<td>Scheme</td><td></td><td>0.64</td><td>0.64</td>',
        '<td>Scheme</td><td></td><td>0.64</td><td>0.64</td><tr></tr>'
        '<td>Incomplete</td><td></td><td>0.00</td>',
    )
    with pytest.raises(DataError, match='Invalid SAP cash memo promotion row'):
        parse_commercial(html)

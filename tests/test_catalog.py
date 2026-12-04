"""Create-only catalog behavior with synthetic SDK responses, no live writes."""
import copy
from dataclasses import replace
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from salesflo_qb.businesses import Businesses
from salesflo_qb.config import Config
from salesflo_qb.domain import DataError
from salesflo_qb.posting import company_key
from salesflo_qb.quickbooks.catalog import create_missing, customer_name, margin_value, plans
from salesflo_qb.storage import Store
from test_invoice_preview import commercial_html, preview_inputs
from test_batch import batch_setup


@pytest.fixture
def catalog_inputs(preview_inputs):
    invoice, commercial, qb, _ = copy.deepcopy(preview_inputs)
    template = {'ListID': 'TEMPLATE', 'FullName': 'Existing Inventory', 'type': 'Inventory', 'IsActive': 'true',
                'IncomeAccountRef': {'ListID': 'SALES'}, 'COGSAccountRef': {'ListID': 'COGS'},
                'AssetAccountRef': {'ListID': 'STOCK'}}
    qb['items'].append(template)
    qb['preferences'] = {'AccountingPreferences': {'IsUsingAuditTrail': 'true'}}
    return SimpleNamespace(source=invoice.source, invoice=invoice, commercial=commercial), qb


def response_for(packet):
    body = list(ET.fromstring(packet['add']).find('./QBXMLMsgsRq'))[0][0]
    root = ET.Element('QBXML')
    rs = ET.SubElement(ET.SubElement(root, 'QBXMLMsgsRs'), body.tag + 'Rs', statusCode='0')
    record = ET.SubElement(rs, body.tag.replace('Add', 'Ret'))
    ET.SubElement(record, 'ListID').text = 'NEW-' + packet['name']
    ET.SubElement(record, 'FullName').text = packet['name']
    ET.SubElement(record, 'IsActive').text = 'true'
    for field in body:
        if field.tag not in ('Name', 'IsActive'):
            record.append(copy.deepcopy(field))
    return {'result': 'ok', 'response': ET.tostring(root, encoding='unicode')}


def test_new_records_then_skip_every_saved_mapping(tmp_path, catalog_inputs):
    row, qb = catalog_inputs
    packets = []
    def writer(packet):
        packets.append(packet)
        return response_for(packet)
    with Store(tmp_path/'mapping.sqlite3', business_id='A') as store:
        assert create_missing([row], qb, store, qb['company_file'], '11', 'TEMPLATE', writer) == 3
        assert create_missing([row], qb, store, qb['company_file'], '20', None, writer) == 0
        assert len(packets) == 3
        customer = ET.fromstring(packets[0]['add']).find('.//CustomerAdd')
        assert customer.findtext('AccountNumber') == row.source.customer_code
        assert customer.find('OpenBalance') is None
        item = ET.fromstring(packets[1]['add']).find('.//ItemInventoryAdd')
        assert item.findtext('SalesPrice') == '10'
        assert item.findtext('PurchaseCost') == '8.90'
        assert item.findtext('COGSAccountRef/ListID') == 'COGS'
        assert item.find('QuantityOnHand') is None
        saved = store.mapping(company_key(qb['company_file']), row.invoice, 'item', 'SKU00001')
        assert saved['unit_conversion'] == '1' and saved['version'] == 1


def test_existing_mapping_is_never_recreated_even_when_inactive_or_missing(tmp_path, catalog_inputs):
    row, qb = catalog_inputs
    with Store(tmp_path/'mapping.sqlite3') as store:
        with store.db:
            store.save_mapping(company_key(qb['company_file']), row.source.origin, row.source.distributor,
                               'item', 'SKU00001', 'OLD-MISSING-ID')
        pending = plans(row.invoice, row.commercial, qb, store, qb['company_file'], '11', 'TEMPLATE')
        assert [(kind, code) for kind, code, _ in pending] == [('customer', 'NTEST'), ('item', 'SKU00002')]


def test_user_example_cost(tmp_path, catalog_inputs):
    row, qb = catalog_inputs
    from decimal import Decimal
    row.invoice.details.lines[0].price_ex_tax_raw = '120'
    # Directly use a fully consistent one-line invoice and report.
    line = row.invoice.details.lines[0]
    row.invoice.details.lines = [replace(line, quantity_raw='1', price_with_tax_raw='120', total_raw='120')]
    row.source.amount_raw = row.invoice.details.metadata['_total'] = row.invoice.details.footer_total_raw = '120'
    report = row.commercial
    report['lines'] = [report['lines'][0]]
    source = report['lines'][0]
    source.update({'unit': '1', 'tp per unit exc.tax': '120', 'gross amount': '120', 'total discount': '0',
                   'gross amount after discount': '120', 'invoice amount': '120', 'net amount': '120', 'non atl 2.50%': '0'})
    report['totals'].update({key: source[key] for key in ('gross amount', 'total discount', 'gross amount after discount', 'invoice amount', 'net amount', 'non atl 2.50%')})
    # Remove advance tax: there is no tax on this illustrative invoice.
    for record in [source, report['totals']]:
        record.pop('non atl 2.50%')
    report['promotions'] = []
    report['promotion_total_raw'] = '0'
    with Store(tmp_path/'mapping.sqlite3') as store:
        pending = plans(row.invoice, report, qb, store, qb['company_file'], '11', 'TEMPLATE')
        assert pending[1][2].findtext('SalesPrice') == '120'
        assert Decimal(pending[1][2].findtext('PurchaseCost')) == Decimal('106.80')


def test_partial_failure_keeps_confirmed_ids_and_retry_skips_them(tmp_path, catalog_inputs):
    row, qb = catalog_inputs
    calls = []
    def writer(packet):
        calls.append(packet['name'])
        if len(calls) == 2:
            raise DataError('Timeout')
        return response_for(packet)
    with Store(tmp_path/'mapping.sqlite3') as store:
        with pytest.raises(DataError, match='Timeout'):
            create_missing([row], qb, store, qb['company_file'], '11', 'TEMPLATE', writer)
        assert store.mapping(company_key(qb['company_file']), row.invoice, 'customer', row.source.customer_code)
        assert create_missing([row], qb, store, qb['company_file'], '11', 'TEMPLATE', writer) == 2
        assert calls.count(customer_name(row.source.customer_name, row.source.customer_code)) == 1


@pytest.mark.parametrize('failure', ['company', 'cartons', 'template', 'source'])
def test_preflight_errors_do_not_write(tmp_path, catalog_inputs, failure):
    row, qb = catalog_inputs
    if failure == 'company': qb['company_file'] = r'C:\Other.qbw'
    if failure == 'cartons': row.commercial['lines'][0]['ctn'] = '1'
    if failure == 'template': qb['items'][-1]['AssetAccountRef'] = {}
    if failure == 'source': row.commercial['customer_code'] = 'OTHER'
    writes = []
    with Store(tmp_path/'mapping.sqlite3') as store, pytest.raises(DataError):
        create_missing([row], qb, store, r'C:\Test\Sandbox.qbw', '11', 'TEMPLATE', writes.append)
    assert writes == []


def test_margin_saved_per_business_and_validated(tmp_path):
    import json
    from pathlib import Path
    businesses = Businesses(tmp_path/'review.sqlite3', tmp_path/'configs')
    a = businesses.create('A', 'alpha', distribution_margin_percent='11')
    b = businesses.create('B', 'beta', distribution_margin_percent='7.5')
    assert json.loads(Path(a['config_file']).read_text())['distribution_margin_percent'] == '11'
    assert json.loads(Path(b['config_file']).read_text())['distribution_margin_percent'] == '7.5'
    assert Config.read(a['config_file']).origin == 'https://alpha.salesflo.com'
    for value in ('-1', '101', 'NaN', '', '11%'):
        with pytest.raises(DataError): margin_value(value)


@pytest.mark.parametrize('change', ['id', 'price', 'status', 'account'])
def test_unconfirmed_response_is_not_mapped(tmp_path, catalog_inputs, change):
    row, qb = catalog_inputs
    def writer(packet):
        result = response_for(packet)
        root = ET.fromstring(result['response'])
        if change == 'id': root.find('.//ListID').text = ''
        elif change == 'status': root.find('.//QBXMLMsgsRs')[0].set('statusCode', '99')
        elif packet['kind'] == 'ItemInventoryAdd':
            root.find('.//' + ('SalesPrice' if change == 'price' else 'COGSAccountRef/ListID')).text = '999'
        result['response'] = ET.tostring(root, encoding='unicode')
        return result
    with Store(tmp_path/'mapping.sqlite3') as store:
        with pytest.raises(DataError, match='could not be confirmed'):
            create_missing([row], qb, store, qb['company_file'], '11', 'TEMPLATE', writer)
        assert store.mapping(company_key(qb['company_file']), row.invoice, 'item', 'SKU00001') is None


def test_service_refreshes_created_records_and_keeps_manual_adjustment_mappings(batch_setup):
    from datetime import date
    from salesflo_qb.batch import DISCOUNT, ADVANCE_TAX
    service, state = batch_setup
    from test_batch import track_quickbooks_reads
    reads = track_quickbooks_reads(service)
    state['qb']['items'].append({'ListID': 'TEMPLATE', 'FullName': 'Inventory Template',
        'type': 'Inventory', 'IsActive': 'true', 'IncomeAccountRef': {'ListID': 'SALES'},
        'COGSAccountRef': {'ListID': 'COGS'}, 'AssetAccountRef': {'ListID': 'STOCK'}})
    row = service.fetch(date(2026, 11, 24), date(2026, 11, 24))[0]
    with service.store(service.review_db) as store, store.db:
        for code, name in [(DISCOUNT, 'disc'), (ADVANCE_TAX, 'adv-tax')]:
            item = next(item for item in state['qb']['items'] if item['FullName'] == name)
            store.save_mapping(company_key(service.company_file), row.source.origin, row.source.distributor,
                               'item', code, item['ListID'])
    writes = []
    def creator(packet):
        writes.append(packet)
        response = response_for(packet)
        record = ET.fromstring(response['response']).find('.//QBXMLMsgsRs')[0][0]
        target = {tag: record.findtext(tag) for tag in ('ListID', 'FullName', 'IsActive')}
        target['type'] = 'Inventory' if packet['kind'] == 'ItemInventoryAdd' else 'Customer'
        state['qb']['items' if target['type'] == 'Inventory' else 'customers'].append(target)
        return response
    service.create_missing_records(row, '11', 'TEMPLATE', creator=creator)
    assert row.status == 'Ready'
    assert row.preview['customer']['quickbooks_customer']['ListID'].startswith('NEW-')
    service.create_missing_records(row, '25', None, creator=creator)
    assert len(writes) == 3 and row.status == 'Ready'
    assert sum(read.get('include_lists', False) for read in reads) == 5

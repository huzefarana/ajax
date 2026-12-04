import json
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from salesflo_qb.cli import main
from salesflo_qb.domain import DataError
from salesflo_qb.quickbooks.inspect import parse_inspection, query_xml


def response(kind, records='', status='0', extra=''):
    return (f'<QBXML><QBXMLMsgsRs><{kind}QueryRs statusCode="{status}" {extra}>'
            f'{records}</{kind}QueryRs></QBXMLMsgsRs></QBXML>')


def payload():
    return {'company_file': r'C:\Test\Sandbox.qbw', 'versions': ['6.0', '13.0'],
            'responses': {
                'Company': [response('Company', '<CompanyRet><CompanyName>Sandbox</CompanyName></CompanyRet>')],
                'Customer': [response('Customer', '<CustomerRet><ListID>C1</ListID>'
                                     '<FullName>ZAMZAM STORE</FullName><IsActive>true</IsActive></CustomerRet>')],
                'Item': [response('Item', '<ItemDiscountRet><ListID>I1</ListID><FullName>disc</FullName>'
                                 '<AccountRef><ListID>A1</ListID><FullName>Discounts</FullName></AccountRef>'
                                 '</ItemDiscountRet><ItemOtherChargeRet><ListID>I2</ListID>'
                                 '<FullName>adv-tax</FullName></ItemOtherChargeRet>')]}}


def test_queries_are_read_only_and_names_are_xml_escaped():
    for kind in ('Company', 'Customer', 'Item'):
        xml = query_xml(kind, ['A & B <test>'] if kind != 'Company' else None)
        query = ET.fromstring(xml).find('./QBXMLMsgsRq/' + kind + 'QueryRq')
        assert query is not None
        if kind != 'Company':
            assert query.findtext('FullName') == 'A & B <test>'
    with pytest.raises(DataError):
        query_xml('InvoiceAdd')
    with pytest.raises(DataError):
        query_xml('Item', [' '])
    query = ET.fromstring(query_xml('Item')).find('./QBXMLMsgsRq/ItemQueryRq')
    assert query.get('iterator') == 'Start'
    assert query.findtext('MaxReturned') == '100'
    assert query.findtext('ActiveStatus') == 'All'


def test_records_include_identity_types_accounts_and_missing_names():
    report = parse_inspection(payload(), ['zamzam store', 'Missing'], ['disc', 'adv-tax', 'SKU00603'])
    assert report['company']['CompanyName'] == 'Sandbox'
    assert report['items'][0]['ListID'] == 'I1'
    assert report['items'][0]['type'] == 'Discount'
    assert report['items'][0]['AccountRef']['FullName'] == 'Discounts'
    assert report['items'][1]['type'] == 'OtherCharge'
    assert report['missing_customers'] == ['Missing']
    assert report['missing_items'] == ['SKU00603']
    assert report['read_only'] and not report['imported']


@pytest.mark.parametrize('xml', [response('Item', status='500'), '<bad',
                               response('Customer'), response('Item', extra='iteratorRemainingCount="2"')])
def test_failures_and_incomplete_results_are_not_reported_as_success(xml):
    data = payload()
    data['responses']['Item'] = [xml]
    with pytest.raises(DataError):
        parse_inspection(data)


def test_multiple_pages_and_empty_query():
    data = payload()
    data['responses']['Item'].insert(0, response('Item', extra='iteratorRemainingCount="2"'))
    data['responses']['Customer'] = [response('Customer', status='1')]
    report = parse_inspection(data, ['Absent'])
    assert len(report['items']) == 2
    assert report['missing_customers'] == ['Absent']


def test_inventory_part_inspection_keeps_type_id_and_parent_subitem_name():
    data = payload()
    data['responses']['Item'] = [response('Item',
        '<ItemInventoryRet><ListID>INVENTORY-309</ListID><FullName>GLOW Mi:309 FW Mens Power 75ml</FullName>'
        '<IsActive>true</IsActive><SalesPrice>245.90</SalesPrice><QuantityOnHand>12</QuantityOnHand>'
        '<IncomeAccountRef><ListID>INCOME</ListID></IncomeAccountRef>'
        '<COGSAccountRef><ListID>COGS</ListID></COGSAccountRef>'
        '<AssetAccountRef><ListID>ASSET</ListID></AssetAccountRef></ItemInventoryRet>')]
    item = parse_inspection(data)['items'][0]
    assert item['type'] == 'Inventory' and item['ListID'] == 'INVENTORY-309'
    assert item['FullName'] == 'GLOW Mi:309 FW Mens Power 75ml'
    assert item['QuantityOnHand'] == '12' and item['IsActive'] == 'true'
    assert item['COGSAccountRef']['ListID'] == 'COGS'


def test_cli_does_not_open_database_and_reports_missing_names(tmp_path, monkeypatch, capsys):
    from salesflo_qb.quickbooks import inspect
    monkeypatch.setattr(inspect, 'inspect_quickbooks',
                        lambda customers, items: parse_inspection(payload(), customers, items))
    db = tmp_path / 'must-not-exist.sqlite3'
    assert main(['--db', str(db), 'qb-inspect', '--item', 'disc']) == 0
    assert json.loads(capsys.readouterr().out)['items'][0]['type'] == 'Discount'
    assert main(['--db', str(db), 'qb-inspect', '--item', 'missing']) == 2
    assert not db.exists()
    assert not list(tmp_path.iterdir())


def test_bridge_uses_stdin_and_handles_transport_failures(monkeypatch):
    from salesflo_qb.quickbooks import inspect
    monkeypatch.setattr(inspect.os, 'name', 'nt')

    def run(command, **kwargs):
        assert '-EncodedCommand' in command
        assert 'ZAMZAM STORE' not in ' '.join(command)
        requests = json.loads(kwargs['input'])
        assert set(requests) == {'Company', 'Customer', 'Item'}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload()))

    monkeypatch.setattr(inspect.subprocess, 'run', run)
    assert inspect.inspect_quickbooks(['ZAMZAM STORE'])['company']['CompanyName'] == 'Sandbox'
    monkeypatch.setattr(inspect.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=2, stdout='private'))
    with pytest.raises(DataError, match='connection/query failed') as error:
        inspect.inspect_quickbooks()
    assert 'private' not in str(error.value)


def test_authorization_denial_has_actionable_error(monkeypatch):
    from salesflo_qb.quickbooks import inspect
    monkeypatch.setattr(inspect.os, 'name', 'nt')
    monkeypatch.setattr(inspect.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=2, stdout=json.dumps({'stage': 'BeginSession', 'hresult': '80040420'})))
    with pytest.raises(DataError, match='Integrated Applications'):
        inspect.inspect_quickbooks()


def test_identity_only_transport_does_not_request_lists_or_invoices(monkeypatch):
    from salesflo_qb.quickbooks import inspect
    monkeypatch.setattr(inspect.os, 'name', 'nt')
    from salesflo_qb.quickbooks.inspect import inspect_quickbooks
    calls = []
    def transport(requests, expected):
        calls.append((requests, expected))
        data = payload()
        data['responses'] = {'Company': data['responses']['Company']}
        return data
    report = inspect_quickbooks(include_lists=False, transport=transport, expected_company=r'C:\Test\Sandbox.qbw')
    assert set(calls[0][0]) == {'Company'}
    assert calls[0][1] == r'C:\Test\Sandbox.qbw'
    assert report['company']['CompanyName'] == 'Sandbox'
    assert report['customers'] == [] and report['items'] == []


def test_invoice_headers_and_targeted_line_queries():
    header = ET.fromstring(query_xml('Invoice', invoice_lines=False)).find('.//InvoiceQueryRq')
    assert header.findtext('IncludeLineItems') == 'false'
    assert header.get('iterator') == 'Start'
    detail = ET.fromstring(query_xml('Invoice', invoice_ids=['TXN<&', 'TXN2'])).find('.//InvoiceQueryRq')
    assert [node.text for node in detail.findall('TxnID')] == ['TXN<&', 'TXN2']
    assert detail.findtext('IncludeLineItems') == 'true'
    assert detail.get('iterator') is None and detail.find('MaxReturned') is None
    with pytest.raises(DataError):
        query_xml('Invoice', invoice_ids=[])

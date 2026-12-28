"""Desktop transaction query parsing and deterministic invoice XML."""
import xml.etree.ElementTree as ET

from ..domain import DataError, decimal_value


def parse_invoice(record):
    required = ('TxnID', 'EditSequence', 'CustomerRef/ListID', 'TxnDate', 'Subtotal', 'SalesTaxTotal')
    if any(record.findtext(key) is None for key in required):
        raise DataError('Incomplete QuickBooks invoice response')
    return {'txn_id': record.findtext('TxnID'), 'edit_sequence': record.findtext('EditSequence'),
            'customer_id': record.findtext('CustomerRef/ListID'), 'txn_date': record.findtext('TxnDate'),
            'ref_number': record.findtext('RefNumber', ''), 'memo': record.findtext('Memo', ''),
            'source_reference': record.findtext('Other', ''),
            'total': str(decimal_value(record.findtext('Subtotal')) + decimal_value(record.findtext('SalesTaxTotal'))),
            'tax_total': record.findtext('SalesTaxTotal'),
            'lines': [{'item_id': line.findtext('ItemRef/ListID'), 'quantity': line.findtext('Quantity'),
                       'rate': line.findtext('Rate'), 'amount': line.findtext('Amount')}
                      for line in record.findall('InvoiceLineRet')]}


def parse_invoices(pages):
    from .inspect import _response
    result = []
    if not pages:
        raise DataError('Missing invoice query response')
    for i, page in enumerate(pages):
        response = _response(page, 'Invoice')
        if i == len(pages) - 1 and int(response.get('iteratorRemainingCount', '0')):
            raise DataError('Incomplete QuickBooks invoice query')
        result.extend(parse_invoice(record) for record in response.findall('InvoiceRet'))
    ids = [r['txn_id'] for r in result]
    if len(ids) != len(set(ids)):
        raise DataError('Repeated QuickBooks invoice query results')
    return result


def invoice_add_xml(preview, posting_date):
    from datetime import date
    date.fromisoformat(posting_date)
    source_key = preview['source_key']
    memo = 'Salesflo:' + source_key + '|Invoice:' + preview['invoice_number']
    if preview.get('cash_fingerprint'):
        memo += '|Cash:' + preview['cash_fingerprint']
    if len(preview['invoice_number']) > 29:
        raise DataError('Source invoice number exceeds the QuickBooks Other field limit')
    root = ET.Element('QBXML')
    messages = ET.SubElement(root, 'QBXMLMsgsRq', onError='stopOnError')
    request = ET.SubElement(messages, 'InvoiceAddRq', requestID=source_key)
    add = ET.SubElement(request, 'InvoiceAdd')
    customer = ET.SubElement(add, 'CustomerRef')
    ET.SubElement(customer, 'ListID').text = preview['customer']['quickbooks_customer']['ListID']
    ET.SubElement(add, 'TxnDate').text = posting_date
    # QuickBooks chooses its own invoice number. Preserve the complete source
    # reference in Memo and Other rather than truncating it to fit RefNumber.
    ET.SubElement(add, 'IsPending').text = 'false'
    ET.SubElement(add, 'Memo').text = memo
    ET.SubElement(add, 'IsToBePrinted').text = 'false'
    ET.SubElement(add, 'IsToBeEmailed').text = 'false'
    ET.SubElement(add, 'Other').text = preview['invoice_number']
    for line in preview['lines']:
        node = ET.SubElement(add, 'InvoiceLineAdd')
        item = ET.SubElement(node, 'ItemRef')
        ET.SubElement(item, 'ListID').text = line['quickbooks_item']['ListID']
        if line['kind'] == 'product':
            ET.SubElement(node, 'Desc').text = line['source_sku'] + ' - ' + line['quickbooks_item']['FullName']
            ET.SubElement(node, 'Quantity').text = line['quantity']
            ET.SubElement(node, 'Rate').text = line['rate']
        else:
            if line['kind'] == 'rounding':
                ET.SubElement(node, 'Desc').text = 'Salesflo settlement rounding'
            if line['kind'] == 'advance_tax' and line.get('category'):
                ET.SubElement(node, 'Desc').text = 'Advance tax (' + line['category'] + ' ' + line['rate_percent'] + '%)'
            if line['quickbooks_item']['type'] == 'NonInventory':
                ET.SubElement(node, 'Quantity').text = '1'
            ET.SubElement(node, 'Rate').text = line['amount']
        # QBXML requires two decimal places, even for whole-rupee amounts.
        amount = decimal_value(line['amount'])
        formatted = format(amount, '.2f')
        if decimal_value(formatted) != amount:
            raise DataError('QuickBooks line amount requires rounding. Review the invoice before importing.')
        ET.SubElement(node, 'Amount').text = formatted
    return '<?xml version="1.0"?><?qbxml version="6.0"?>' + ET.tostring(root, encoding='unicode'), memo

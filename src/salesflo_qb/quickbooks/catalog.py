"""Create-only customer and inventory setup. Existing mappings always win."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET
from decimal import Decimal, ROUND_HALF_UP

from ..domain import DataError, decimal_value, digest
from ..posting import company_key
from ..salesflo.commercial import COMPACT_TEMPLATE, report_decimal


def margin_value(raw):
    value = decimal_value(str(raw))
    if not 0 <= value <= 100:
        raise DataError('Distribution margin must be between 0 and 100 percent.')
    return value


def envelope(kind, body):
    root = ET.Element('QBXML')
    request = ET.SubElement(ET.SubElement(root, 'QBXMLMsgsRq', onError='stopOnError'), kind + 'Rq')
    request.append(body)
    return '<?xml version="1.0"?><?qbxml version="6.0"?>' + ET.tostring(root, encoding='unicode')


def customer_name(name, code):
    # Stable suffix preserves identity even when a long store name is truncated.
    suffix = ' [' + code + ']'
    if len(suffix) > 24:
        suffix = ' [' + digest(code)[:16] + ']'
    name = ' '.join(name.replace(':', ' ').split())
    return name[:41-len(suffix)] + suffix


def plans(invoice, report, qb, store, company_file, margin, template_id):
    """Validate all requested records before allowing a single add."""
    from ..invoice_preview import build_preview
    # Reuse the complete source reconciliation without needing actual mappings.
    if invoice.details is None or invoice.source.status.casefold() != 'serviced':
        raise DataError('Only complete Serviced invoices can create customers/items.')
    company = company_key(company_file)
    missing = [line for line in invoice.details.lines if not store.mapping(company, invoice, 'item', line.sku)]
    template = None
    if missing:
        templates = [item for item in qb['items'] if item['ListID'] == template_id
                     and item.get('type') == 'Inventory' and item.get('IsActive') == 'true']
        if len(templates) != 1:
            raise DataError('Choose an active Inventory Part item as the account template.')
        template = templates[0]
        for key in ('IncomeAccountRef', 'COGSAccountRef', 'AssetAccountRef'):
            if not template.get(key, {}).get('ListID'):
                raise DataError('The inventory template is missing ' + key)
        if template.get('UnitOfMeasureSetRef'):
            raise DataError('Choose a piece-based inventory template without a unit conversion set.')
    # A temporary target lets the existing preview prove SKU identity, TP, units,
    # taxes, discounts and totals before catalog writes.
    validation_qb = dict(qb)
    customer = {'ListID': 'validation-customer', 'FullName': 'validation-customer', 'IsActive': 'true'}
    products = [dict(ListID=line.sku, FullName=line.sku, IsActive='true', type='Inventory')
                for line in invoice.details.lines]
    adjustments = [dict(ListID='validation-discount', FullName='validation-discount', IsActive='true', type='Discount'),
                   dict(ListID='validation-tax', FullName='validation-tax', IsActive='true', type='OtherCharge')]
    adjustments.append(dict(ListID='validation-rounding', FullName='validation-rounding', IsActive='true', type='OtherCharge'))
    validation_qb.update(customers=[customer], items=products + adjustments)
    preview = build_preview(invoice, report, validation_qb, company_file=company_file,
                            customer_name=customer['FullName'], item_names={line.sku: line.sku for line in invoice.details.lines},
                            discount_name='validation-discount', advance_tax_name='validation-tax',
                            rounding_name='validation-rounding')
    from ..posting import prepare_post
    preview.update(source_invoice=invoice.to_dict(), quickbooks_preferences=qb.get('preferences'))
    prepare_post(preview, preview['calculated_total'])
    result = []
    if not store.mapping(company, invoice, 'customer', invoice.source.customer_code):
        code = invoice.source.customer_code
        if len(code) > 99 or ':' in code or any(ord(char) < 32 for char in code):
            raise DataError('Customer ID cannot be used as a QuickBooks account number/name.')
        body = ET.Element('CustomerAdd')
        ET.SubElement(body, 'Name').text = customer_name(invoice.source.customer_name, code)
        ET.SubElement(body, 'IsActive').text = 'true'
        # No OpenBalance: a new customer starts at zero without an opening transaction.
        ET.SubElement(body, 'AccountNumber').text = code
        result.append(('customer', code, body))
    margin = margin_value(margin)
    for line in missing:
        if not re.fullmatch(r'SKU\d{1,28}', line.sku):
            raise DataError('SKU cannot be used as a QuickBooks item name: ' + line.sku)
        if report.get('template') != COMPACT_TEMPLATE:
            source = next(r for r in report['lines'] if int(r['product code/description'].split()[0]) == int(line.sku[3:]))
            # Detailed reports may contain carton quantities: never assume unit = piece.
            if report_decimal(source['ctn']) != 0 or report_decimal(source['unit']) != line.quantity:
                raise DataError('Automatic SKU creation requires confirmed piece quantities without cartons.')
        rate = decimal_value(line.price_ex_tax_raw)
        cost = (rate * (1 - margin / Decimal('100'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        body = ET.Element('ItemInventoryAdd')
        for key, value in [('Name', line.sku), ('IsActive', 'true')]:
            ET.SubElement(body, key).text = value
        tax_code = template.get('SalesTaxCodeRef/FullName')
        if tax_code:
            ET.SubElement(ET.SubElement(body, 'SalesTaxCodeRef'), 'FullName').text = tax_code
        ET.SubElement(body, 'SalesDesc').text = line.description[:4095]
        ET.SubElement(body, 'SalesPrice').text = str(rate)
        ET.SubElement(ET.SubElement(body, 'IncomeAccountRef'), 'ListID').text = template['IncomeAccountRef']['ListID']
        ET.SubElement(body, 'PurchaseDesc').text = line.description[:4095]
        ET.SubElement(body, 'PurchaseCost').text = str(cost)
        for key in ('COGSAccountRef', 'AssetAccountRef'):
            ET.SubElement(ET.SubElement(body, key), 'ListID').text = template[key]['ListID']
        result.append(('item', line.sku, body))
    return result


def desktop_create(packet):
    if os.name != 'nt':
        raise DataError('QuickBooks creation requires Windows.')
    windows = Path(os.environ.get('SystemRoot', r'C:\Windows'))
    shell = windows / 'SysWOW64/WindowsPowerShell/v1.0/powershell.exe'
    if not shell.is_file():
        shell = windows / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = Path(__file__).with_name('catalog.ps1').read_text(encoding='utf-8')
    command = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    try:
        completed = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
                                   input=json.dumps(packet, ensure_ascii=True), capture_output=True,
                                   encoding='utf-8', timeout=180, check=False)
        result = json.loads(completed.stdout)
        if completed.returncode or not isinstance(result, dict) or result.get('result') != 'ok':
            raise DataError('QuickBooks catalog creation stopped. Recheck the company and authorization; no automatic retry was made.')
        return result
    except (subprocess.TimeoutExpired, OSError, ValueError) as error:
        if isinstance(error, DataError):
            raise
        raise DataError('Catalog creation outcome could not be confirmed. Run creation again to query the exact record before any add.') from None


def create_missing(rows, qb, store, company_file, margin, template_id, writer=desktop_create):
    company = company_key(company_file)
    if company_key(qb['company_file']) != company:
        raise DataError('QuickBooks company differs from the selected business.')
    pending = {}
    for row in rows:
        if row.invoice is None or row.commercial is None:
            raise DataError('Fetch complete invoices before automatic creation.')
        for kind, code, body in plans(row.invoice, row.commercial, qb, store, company_file, margin, template_id):
            key = (row.source.origin, row.source.distributor, kind, code)
            xml = envelope(body.tag, body)
            if key in pending and pending[key][1] != xml:
                raise DataError('Conflicting names or prices for ' + code + '; create from one reviewed invoice at a time.')
            pending[key] = (row, xml, body)
    count = 0
    for (origin, distributor, kind, code), (row, xml, body) in pending.items():
        # The caller keeps the mapping database locked across query/add/save.
        if store.mapping(company, row.invoice, kind, code):
            continue
        response = writer({'company_file': company_file, 'kind': body.tag, 'name': body.findtext('Name'), 'add': xml})
        try:
            if response.get('result') != 'ok':
                raise ValueError()
            root = ET.fromstring(response['response'])
            messages = root.find('./QBXMLMsgsRs')
            if messages is None or len(messages) != 1 or messages[0].get('statusCode') != '0':
                raise ValueError()
            records = list(messages[0])
            record = records[0] if len(records) == 1 else None
            if record is not None and record.tag != ('CustomerRet' if kind == 'customer' else 'ItemInventoryRet'):
                raise ValueError()
            if record is None or not record.findtext('ListID') or record.findtext('FullName') != body.findtext('Name') or record.findtext('IsActive') != 'true':
                raise ValueError()
            for field in body:
                if field.tag in ('Name', 'IsActive'):
                    continue
                paths = [(field.tag + '/' + child.tag, child.text) for child in field] if len(field) else [(field.tag, field.text)]
                for path, expected in paths:
                    actual = record.findtext(path)
                    if field.tag in ('SalesPrice', 'PurchaseCost'):
                        if actual is None or decimal_value(actual) != decimal_value(expected):
                            raise ValueError()
                    elif actual != expected:
                        raise ValueError()
        except (AttributeError, TypeError, KeyError, ET.ParseError, ValueError):
            raise DataError('Creation response could not be confirmed. Recheck the exact QuickBooks record before retrying.') from None
        with store.db:
            store.save_mapping(company, origin, distributor, kind, code, record.findtext('ListID'), '1' if kind == 'item' else '')
        count += 1
    return count

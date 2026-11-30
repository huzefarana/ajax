"""Adapter for the observed ten-column piece-quantity cash memo template."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import re

from ..domain import DataError, decimal_value, normalize
from .commercial import COMPACT_TEMPLATE, printed_total_matches, report_decimal
from .parsers import label_key


def _zero(raw):
    return raw == '-' or report_decimal(raw) == 0


def verify_rounding(invoice, report):
    """Prove compact rounding from precise detail lines, never from a wider tolerance.

    This check is repeated at posting. Parsing alone cannot verify accumulated
    discount rounding because the printed report has already rounded its lines.
    """
    if report.get('template') != COMPACT_TEMPLATE or invoice.details is None:
        raise DataError('Compact rounding verification requires invoice details')
    cent = Decimal('0.01')
    rounded = lambda value: value.quantize(cent, rounding=ROUND_HALF_UP)
    rows = report['lines']
    by_sku = {row['source_sku']: row for row in rows}
    if len(by_sku) != len(rows) or len(rows) != len(invoice.details.lines):
        raise DataError('Compact rounding verification requires distinct matching SKUs')
    gross_total = exact_net_total = rounded_net_total = displayed_discount_total = Decimal('0')
    seen = set()
    for line in invoice.details.lines:
        row = by_sku.get(line.sku)
        if row is None or line.sku in seen:
            raise DataError('Compact rounding verification requires distinct matching SKUs')
        seen.add(line.sku)
        rate = decimal_value(line.price_ex_tax_raw)
        gross = line.quantity * rate
        net = line.total
        discount = gross - net
        if (line.quantity <= 0 or rate < 0 or not 0 <= net <= gross
                or line.quantity != report_decimal(row['unit'])
                or rate != report_decimal(row['tp per unit exc.tax'])
                or gross != report_decimal(row['gross amount'])
                or decimal_value(line.price_tax_raw) != 0
                or decimal_value(line.price_with_tax_raw) != rate
                or rounded(net) != report_decimal(row['net amount'])
                or rounded(discount) != report_decimal(row['total discount'])):
            raise DataError('Compact displayed line does not match rounding of its precise detail amounts')
        displayed_discount = report_decimal(row['total discount'])
        for key in ('gross amount after discount', 'invoice amount'):
            if report_decimal(row[key]) != gross - displayed_discount:
                raise DataError('Compact normalized line amounts do not reconcile')
        if any(report_decimal(row[key]) != 0 for key in ('gst 18%', 'further tax 4%')):
            raise DataError('Compact rounding cannot reconcile additional tax')
        gross_total += gross
        exact_net_total += net
        rounded_net_total += rounded(net)
        displayed_discount_total += displayed_discount
    totals = report['totals']
    invoice_discount = rounded(gross_total - exact_net_total)
    calculated = gross_total - invoice_discount
    if (gross_total != report_decimal(totals['gross amount'])
            or invoice_discount != report_decimal(totals['total discount'])
            or exact_net_total != invoice.source.amount
            or decimal_value(invoice.details.metadata.get('_total', '')) != exact_net_total
            or rounded(exact_net_total) != calculated):
        raise DataError('Compact invoice-level totals do not match its precise detail amounts')
    for key in ('gross amount after discount', 'invoice amount', 'net amount'):
        if report_decimal(totals[key]) != calculated:
            raise DataError('Compact normalized invoice total does not reconcile')
    if any(report_decimal(totals[key]) != 0 for key in ('gst 18%', 'further tax 4%')):
        raise DataError('Compact rounding cannot reconcile additional tax')
    if (invoice.details.footer_total_raw is None
            or decimal_value(invoice.details.footer_total_raw) != rounded_net_total):
        raise DataError('Compact detail footer does not equal the sum of its rounded precise lines')
    return {'line_count': len(rows), 'precise_net_total': str(exact_net_total),
            'rounded_line_net_sum': str(rounded_net_total),
            'displayed_line_discount_sum': str(displayed_discount_total),
            'invoice_discount': str(invoice_discount), 'calculated_total': str(calculated)}


def parse_compact(soup, rows, headers):
    metadata = {}
    identity_fields = {'invoice no #', 'm/s', 'date/day', 'order date', 'invoice status'}
    for row in soup.select('table.storeinfo tr'):
        cells = row.find_all(['th', 'td'], recursive=False)
        if len(cells) != 2 or cells[0].name != 'th':
            continue
        key = label_key(cells[0].get_text(' ', strip=True)).strip()
        if key not in identity_fields:
            continue
        if key in metadata:
            raise DataError('Duplicate commercial invoice identity field')
        metadata[key] = normalize(cells[1].get_text(' ', strip=True))
    if any(not metadata.get(key) for key in ('invoice no #', 'm/s', 'date/day')):
        raise DataError('Commercial invoice identity or dates are missing')
    customer = re.fullmatch(r'(.+?)\s*\[\s*([^\[\]]+)\s*\]', metadata['m/s'])
    if not customer:
        raise DataError('Commercial invoice customer code is missing/ambiguous')
    footers = [row for row in rows if row.get('id') == 'footer']
    if len(footers) != 1:
        raise DataError('Expected one commercial invoice footer')
    source_lines, items, codes = [], [], set()
    footer = None
    for row in rows[1:]:
        cells = row.find_all(['td', 'th'], recursive=False)
        values = [normalize(cell.get_text(' ', strip=True)) for cell in cells]
        if not any(values):
            continue
        if len(cells) != len(headers) or any(cell.get('colspan', '1') not in ('', '1') for cell in cells):
            raise DataError('Incomplete or ambiguous compact invoice row')
        raw = dict(zip(headers, values))
        if row is footers[0]:
            footer = raw
            break
        sku = raw['sku code']
        if not re.fullmatch(r'SKU\d+', sku) or not raw['item / product name'] or int(sku[3:]) in codes:
            raise DataError('Compact invoice SKU is missing, duplicated or unsupported')
        codes.add(int(sku[3:]))
        if not _zero(raw['ctn']) or not _zero(raw['free units']):
            raise DataError('Compact invoice supports piece quantities without cartons or free units only')
        quantity = report_decimal(raw['pcs'])
        rate = report_decimal(raw['t.p. per box'])
        gross = report_decimal(raw['gross amount'])
        discount = report_decimal(raw['total discount'])
        net = report_decimal(raw['net amount'])
        net_rate = report_decimal(raw['n.p per box'])
        if (quantity <= 0 or quantity != quantity.to_integral_value() or rate < 0
                or quantity * rate != gross or not 0 <= discount <= gross
                or abs(gross - discount - net) > Decimal('0.01')
                or abs(net / quantity - net_rate) > Decimal('0.01')):
            raise DataError('Compact invoice quantities, prices or discounts do not reconcile')
        source_lines.append(raw)
        items.append({'product code/description': sku[3:] + ' ' + raw['item / product name'],
                      'source_sku': sku, 'unit': raw['pcs'], 'tp per unit exc.tax': raw['t.p. per box'],
                      'gross amount': raw['gross amount'], 'total discount': raw['total discount'],
                      'gross amount after discount': str(gross - discount), 'gst 18%': '0',
                      'further tax 4%': '0', 'invoice amount': str(gross - discount), 'net amount': raw['net amount']})
    if not items or footer is None:
        raise DataError('Commercial invoice products/footer are missing')
    gross = report_decimal(footer['gross amount'])
    discount = report_decimal(footer['total discount'])
    if (gross < 0 or not 0 <= discount <= gross or not _zero(footer['ctn']) or not _zero(footer['free units'])
            or report_decimal(footer['pcs']) != sum((report_decimal(row['unit']) for row in items), Decimal('0'))):
        raise DataError('Compact invoice footer quantities or amounts are invalid')
    if sum((report_decimal(item['gross amount']) for item in items), Decimal('0')) != gross:
        raise DataError('Compact invoice gross line/footer amounts do not agree')
    # Discount line/footer differences are verified against the precise detail
    # amounts before preview/import; a printed report alone is insufficient.
    calculated = gross - discount
    totals = {'gross amount': footer['gross amount'], 'total discount': footer['total discount'],
              'gross amount after discount': str(calculated), 'gst 18%': '0', 'further tax 4%': '0',
              'invoice amount': str(calculated), 'net amount': str(calculated)}
    report = {'template': COMPACT_TEMPLATE, 'invoice_number': metadata['invoice no #'],
              'customer_name': normalize(customer[1]), 'customer_code': normalize(customer[2]),
              'metadata': metadata, 'lines': items, 'totals': totals,
              'printed_net_amount_raw': footer['net amount'],
              'source_columns': headers, 'source_lines': source_lines, 'source_totals': footer,
              'advance_tax': {'column': None, 'category': 'None', 'rate_percent': '0'}}
    if not printed_total_matches(report, calculated):
        raise DataError('Compact invoice printed total does not match the calculated total under its rounding rule')
    # Repeated monetary summaries must agree; Special TO is a separate adjustment
    # whose nonzero variants have not been observed or approved.
    for row in soup.find_all('tr'):
        cells = row.find_all('td', recursive=False)
        if len(cells) != 2:
            continue
        label, raw = [normalize(cell.get_text(' ', strip=True)) for cell in cells]
        key = label_key(label).strip()
        if key in ('gross amount', 'total discount') and report_decimal(raw) != report_decimal(totals[key]):
            raise DataError('Compact invoice summary differs from its footer')
        if key == 'net invoice amount' and report_decimal(raw) != report_decimal(footer['net amount']):
            raise DataError('Compact invoice printed summary differs from its footer')
        if key == 'special to' and report_decimal(raw) != 0:
            raise DataError('Compact invoice with nonzero Special TO requires review')
    promo_tables = [t for t in soup.select('table.FreeProducts') if 'Promotions Applied' in t.get_text(' ', strip=True)]
    if len(promo_tables) != 1:
        raise DataError('Expected one commercial invoice promotion summary')
    promotions, promotion_total = [], None
    for row in promo_tables[0].find_all('tr'):
        if row.find_parent('table') is not promo_tables[0]:
            continue
        cells = row.find_all('td', recursive=False)
        if not cells:
            continue
        if len(cells) != 2:
            raise DataError('Unsupported compact invoice promotion row')
        label, raw = [normalize(cell.get_text(' ', strip=True)) for cell in cells]
        key = label_key(label).strip()
        if key == 'discount summary':
            continue
        report_decimal(raw)
        if key in ('total', 'total discount'):
            if promotion_total is not None:
                raise DataError('Duplicate promotion total')
            promotion_total = raw
        else:
            promotions.append({'description': label, 'amount_raw': raw})
    if promotion_total is None:
        raise DataError('Promotion total is missing')
    report.update(promotions=promotions, promotion_total_raw=promotion_total)
    return report

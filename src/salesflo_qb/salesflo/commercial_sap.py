"""Parse the SAP cash memo with unit quantities and a separate promotion table."""
from decimal import Decimal, ROUND_HALF_UP
import re

from ..domain import DataError, normalize
from .commercial import report_decimal
from .parsers import label_key


SAP_TEMPLATE = 'sap-cash-memo-v1'
LINE_TOLERANCE = Decimal('0.01')
SAP_COLUMNS = ('sr.#', 'sap code', 'sku code', 'sap product description', 'weight ml/gm',
               'qty in units', 'trade price', 'scheme/t.o discount', 'other discounts',
               'accumulative discount', 'total net amount')


def _values(row):
    return [normalize(cell.get_text(' ', strip=True))
            for cell in row.find_all(['td', 'th'], recursive=False)]


def _fields(rows, required):
    fields = {}
    for row in rows:
        values = _values(row)
        if len(values) != 2 or (key := label_key(values[0])) not in required:
            continue
        if key in fields:
            raise DataError('Duplicate SAP cash memo field: ' + key)
        fields[key] = values[1]
    if any(not fields.get(key) for key in required):
        raise DataError('SAP cash memo fields are missing')
    return fields


def _check_line_amount(code, field, expected, actual):
    difference = abs(actual - expected)
    if difference > LINE_TOLERANCE:
        raise DataError(f'SAP cash memo {code} {field} mismatch. Expected {expected}, '
                        f'reported {actual}, difference {difference}.')


def verified_discount_rounding(report):
    """Recompute the one printed percentage on the post-scheme base, before rounding."""
    if report.get('template') != SAP_TEMPLATE or not report.get('other_discount_rate'):
        return False
    rate = report_decimal(report['other_discount_rate']) / 100
    if not 0 < rate < 1:
        return False

    def money(value):
        return value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    gross = scheme = precise = Decimal(0)
    lines = report['source_lines']
    if not lines or len(lines) != len(report['lines']):
        return False
    for raw, item in zip(lines, report['lines']):
        amount = report_decimal(raw['qty in units']) * report_decimal(raw['trade price'])
        offer = report_decimal(raw['scheme/t.o discount'])
        other = (amount - offer) * rate
        if (amount < offer or money(other) != report_decimal(raw['other discounts'])
                or money(offer + other) != report_decimal(raw['accumulative discount'])
                or money(offer + other) != report_decimal(item['total discount'])
                or amount != report_decimal(item['gross amount'])):
            return False
        gross += amount
        scheme += offer
        precise += other
    footer = report['source_totals']
    discount = scheme + money(precise)
    return (scheme == report_decimal(footer['scheme/t.o discount'])
            and money(precise) == report_decimal(footer['other discounts'])
            and money(precise) == report_decimal(report['other_discount_applied'])
            and discount == report_decimal(footer['accumulative discount'])
            and discount == report_decimal(report['totals']['total discount'])
            and discount == report_decimal(report['promotion_total_raw'])
            and discount == sum(report_decimal(p['amount_raw']) for p in report['promotions'])
            and gross - discount == report_decimal(report['totals']['net amount']))


def parse_sap(soup, rows, headers):
    identity = _fields(soup.select('table.storeinfo tr'),
                       ('cash memo / invoice no', 'customer code', 'store name / owner name', 'invoice date'))
    footers = [index for index, row in enumerate(rows) if row.get('id') == 'footer']
    if len(footers) != 1 or footers[0] < 2:
        raise DataError('Expected SAP cash memo product rows and one footer')
    footer_index = footers[0]
    cells = rows[footer_index].find_all(['td', 'th'], recursive=False)
    values = _values(rows[footer_index])
    if (len(values) != 7 or label_key(values[0]) != 'total' or cells[0].get('colspan') != '5'
            or any(cell.get('colspan', '1') not in ('', '1') for cell in cells[1:])):
        raise DataError('Unexpected SAP cash memo footer layout')
    footer = dict(zip(SAP_COLUMNS[5:], values[1:]))
    source_lines, items, codes = [], [], set()
    for row in rows[1:footer_index]:
        cells = row.find_all(['td', 'th'], recursive=False)
        values = _values(row)
        if len(values) != len(headers) or any(cell.get('colspan', '1') not in ('', '1') for cell in cells):
            raise DataError('Unexpected SAP cash memo product row')
        raw = dict(zip(headers, values))
        sku = re.fullmatch(r'SKU(\d+)', raw['sku code'])
        description = raw['sap product description']
        if not sku or not description or int(sku[1]) in codes:
            raise DataError('SAP cash memo SKU or description is missing, invalid or duplicated')
        codes.add(int(sku[1]))
        quantity, rate, scheme, other, discount, net = (report_decimal(raw[key]) for key in SAP_COLUMNS[5:])
        gross = quantity * rate
        code = raw['sku code']
        if quantity <= 0 or quantity != quantity.to_integral_value():
            raise DataError(f'SAP cash memo {code} requires a positive whole quantity, reported {quantity}.')
        if min(rate, scheme, other, discount, net) < 0 or discount > gross:
            raise DataError(f'SAP cash memo {code} invalid amounts. Gross {gross}, scheme {scheme}, '
                            f'other discount {other}, total discount {discount}, net {net}.')
        # Independently rounded display fields may differ by one paisa.
        # Check both paths to prevent two rounding allowances from stacking.
        _check_line_amount(code, 'discount', scheme + other, discount)
        _check_line_amount(code, 'net', gross - discount, net)
        _check_line_amount(code, 'net after scheme and other discounts', gross - scheme - other, net)
        source_lines.append(raw)
        items.append({'product code/description': sku[1] + ' ' + description, 'ctn': '0',
                      'unit': raw['qty in units'], 'tp per unit exc.tax': raw['trade price'],
                      'gross amount': str(gross), 'total discount': raw['accumulative discount'],
                      'gross amount after discount': str(net), 'gst 18%': '0', 'further tax 4%': '0',
                      'invoice amount': str(net), 'net amount': raw['total net amount']})
    # Salesflo rounds displayed line discounts separately from the invoice footer.
    rounded_fields = {'other discounts', 'accumulative discount', 'total net amount'}
    discount_mismatch = None
    for key, raw in footer.items():
        line_sum = sum(report_decimal(line[key]) for line in source_lines)
        tolerance = Decimal('0.01') if key in rounded_fields else Decimal('0')
        if abs(report_decimal(raw) - line_sum) > tolerance:
            message = (f'SAP cash memo line/footer discrepancy: {key}. '
                       f'Lines {line_sum}, footer {raw}, difference {abs(report_decimal(raw) - line_sum)}.')
            if key not in ('other discounts', 'accumulative discount'):
                raise DataError(message)
            discount_mismatch = discount_mismatch or message
    gross = sum(Decimal(item['gross amount']) for item in items)
    discount = report_decimal(footer['accumulative discount'])
    net = report_decimal(footer['total net amount'])
    if (report_decimal(footer['scheme/t.o discount']) + report_decimal(footer['other discounts']) != discount
            or gross - discount != net):
        raise DataError('SAP cash memo footer amounts do not reconcile')
    payable = _fields(soup.find_all('tr'), ('gross payable amount', 'advance c.a', 'net payable amount'))
    if (report_decimal(payable['advance c.a']) != 0 or report_decimal(payable['gross payable amount']) != net
            or report_decimal(payable['net payable amount']) != net):
        raise DataError('SAP cash memo payable amounts require review')
    table = rows[0].find_parent('table')
    promotion_tables = [nested for nested in table.find_all('table')
                        if nested.find('td', string=re.compile(r'^\s*Promotion Applied\s*$'))]
    if len(promotion_tables) != 1:
        raise DataError('Expected one SAP cash memo promotion summary')
    promo_rows = []
    for row in promotion_tables[0].find_all('tr'):
        values = _values(row)
        # Trade offers can share both type and group. Other discounts may
        # share just the type and repeat the group with each promotion.
        if len(values) > 6:
            cells = row.find_all(['td', 'th'], recursive=False)
            shared = 2 if cells[1].has_attr('rowspan') else 1
            width = 6 - shared
            if ((len(values) - shared) % width != 0
                    or any(not re.fullmatch(r'[2-9]|[1-9]\d+', cell.get('rowspan', ''))
                           for cell in cells[:shared])):
                raise DataError('Invalid SAP cash memo promotion row')
            promo_rows.extend(values[:shared] + values[index:index + width]
                              for index in range(shared, len(values), width))
        else:
            promo_rows.append(values)
    promo_rows = [values for values in promo_rows if values]
    if (len(promo_rows) < 3 or promo_rows[0] != ['Promotion Applied']
            or list(map(label_key, promo_rows[1])) != [
                'promotion column/type', 'promotion groups', 'promotion description',
                'discount %', 'discount amount', 'total applied']
            or len(promo_rows[-1]) != 6 or label_key(promo_rows[-1][0]) != 'total'):
        raise DataError('Unexpected SAP cash memo promotion layout')
    promotions = []
    for values in promo_rows[2:-1]:
        if len(values) != 6 or not values[2] or report_decimal(values[-1]) < 0:
            raise DataError('Invalid SAP cash memo promotion row')
        promotions.append({'description': values[2], 'amount_raw': values[-1]})
    promotion_total = promo_rows[-1][-1]
    if (report_decimal(promotion_total) != discount
            or sum(report_decimal(p['amount_raw']) for p in promotions) != discount):
        raise DataError('SAP cash memo promotions do not reconcile with the discount')
    totals = {'gross amount': str(gross), 'total discount': footer['accumulative discount'],
              'gross amount after discount': str(net), 'gst 18%': '0', 'further tax 4%': '0',
              'invoice amount': str(net), 'net amount': footer['total net amount']}
    report = {'template': SAP_TEMPLATE, 'invoice_number': identity['cash memo / invoice no'],
            'customer_code': identity['customer code'], 'customer_name': identity['store name / owner name'],
            'metadata': {**identity, 'date/day': identity['invoice date']}, 'lines': items, 'totals': totals,
            'promotions': promotions, 'promotion_total_raw': promotion_total,
            'source_columns': headers, 'source_lines': source_lines, 'source_totals': footer,
            'advance_tax': {'column': None, 'category': 'None', 'rate_percent': '0'}}
    if discount_mismatch:
        other_rows = [r for r in promo_rows[2:-1] if label_key(r[0]) == 'other discount']
        if len(other_rows) != 1 or not re.fullmatch(r'\d{1,2}(?:\.\d{1,6})?\s*%', other_rows[0][3]):
            raise DataError(discount_mismatch)
        report['other_discount_rate'] = other_rows[0][3].rstrip('%').strip()
        report['other_discount_applied'] = other_rows[0][-1]
        if not verified_discount_rounding(report):
            raise DataError(discount_mismatch)
    return report

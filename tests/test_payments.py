from decimal import Decimal
from datetime import date
from types import SimpleNamespace

import pytest

from salesflo_qb.domain import DataError
from salesflo_qb.cash import classify
from salesflo_qb.invoice_preview import settlement_adjustment
from salesflo_qb.salesflo.payments import Payment, match_payment, parse_ledger, settlement_dates


@pytest.mark.parametrize('net,target,route', [
    ('509.91', '510.00', 'Cash'), ('6771.11', '6771.00', 'Credit'),
    ('3379.50', '3379.00', 'Credit'), ('890.40', '890.00', 'Cash'),
    ('3895.68', '3896.00', 'Cash'), ('100.50', '101.00', 'Cash'),
    ('100.51', '100.00', None), ('100.49', '101.00', None),
])
def test_ledger_rounding_without_printed_summary(net, target, route):
    source = SimpleNamespace(invoice_number='I1', customer_code='S1', amount=Decimal(net),
                             origin='https://synthetic.invalid', distributor='D1', raw_cells=['', '', '', 'LF1'])
    report = dict(invoice_number='I1', customer_code='S1',
                  totals={'net amount': net, 'gross amount': net, 'total discount': '0'})
    payment = Payment(Decimal(target), Decimal(target) if route == 'Cash' else Decimal(0))
    if route is None:
        with pytest.raises(DataError, match='more than 0.50'):
            classify('', source, report, payment)
        report['settlement'] = {'amount': target}
        with pytest.raises(DataError, match='cannot be explained'):
            settlement_adjustment(report)
        return
    assert classify('', source, report, payment) == route
    assert settlement_adjustment(report) == Decimal(target) - Decimal(net)
    html = '<table><th>Total Credit Amount:</th><td>13,744.00</td><th>Last payment Value:</th><td>948</td></table>'
    assert classify(html, source, report, payment) == route
    with pytest.raises(DataError, match='Partial payment'):
        classify(html, source, report, Payment(Decimal(target), Decimal('1')))


def test_daily_cash_names_each_blocking_invoice():
    from salesflo_qb.batch import ReviewRow
    from salesflo_qb.cash import partition
    sources = [SimpleNamespace(key=n, invoice_number=n, settlement_date='2026-12-28',
                               origin='https://synthetic.invalid', distributor='D1', raw_cells=['', '', '', 'LF1'])
               for n in ('A', 'B123', 'C456')]
    rows = [ReviewRow(sources[0], route='Cash'), ReviewRow(sources[1], reason='Missing ledger'),
            ReviewRow(sources[2], reason='Invalid report')]
    partition(rows, sources, 'cash')
    assert rows[0].blocked and 'B123' in rows[0].reason and 'C456' in rows[0].reason
    assert rows[1].reason == 'Missing ledger' and rows[2].reason == 'Invalid report'


def test_settlement_uses_local_close_time_and_skips_open_loads():
    today = date(2026, 12, 28)
    rows = [['1', 'LF1', '', '', '', '2026-12-26', '28 Dec 2026 12:18:57 AM'],
            ['2', 'LF2', '', '', '', '2026-12-26', '-']]
    assert settlement_dates(rows, today) == {'LF1': '2026-12-28', 'LF2': None}
    with pytest.raises(DataError, match='Multiple settlement'):
        settlement_dates(rows + [rows[0]], today)
    rows[0][-1] = 'invalid'
    with pytest.raises(DataError, match='timestamp'):
        settlement_dates(rows, today)


def test_previous_working_day_skips_only_sunday():
    from salesflo_qb.batch import previous_working_day
    assert previous_working_day(date(2026, 12, 28)) == date(2026, 12, 26)
    assert previous_working_day(date(2026, 12, 27)) == date(2026, 12, 26)
    assert previous_working_day(date(2026, 12, 26)) == date(2026, 12, 25)


def ledger(*transactions):
    def row(values):
        return '<tr>' + ''.join(f'<td>{value}</td>' for value in values) + '</tr>'
    header = row(['#', 'Store', 'User', 'Trans. Date', 'Trans. Type', 'Trans. Reference',
                  'Ref. Invoice', 'Trans. Received From', '', '', 'Trans. Amount'])
    body = ''.join(row(['1', 'Shop [ S1 ]', '', date, kind, ref, invoice, origin, '', '', amount])
                   for date, kind, ref, invoice, origin, amount in transactions)
    return '<table>' + header + body + row(['Total', '0']) + '</table>'


ISSUE = ('21 Dec 2026', 'Invoice', 'I1', 'I1', 'Stock Allocation', '-1,200.00')
CASH = ('22 Dec 2026', 'Cash', 'CN1', 'I1', 'Load Form Settlement', '1,200.00')


def test_exact_reference_and_payment_date():
    prior = ('21 Dec 2026', 'Invoice Reversal', 'I10', '', 'Load Form Settlement', '1,200.00')
    rows = parse_ledger(ledger(prior, ISSUE, CASH), 'S1')
    payment = match_payment(rows, 'I1', True)
    assert payment.received == Decimal(1200) and payment.outstanding == 0
    assert payment.date == '2026-12-22' and payment.reference == 'CN1'
    assert match_payment(rows[:-1], 'I1', True).outstanding == Decimal(1200)
    with pytest.raises(DataError, match='unconfirmed'):
        match_payment(rows[:-1], 'I1', False)


def test_mismatched_store_and_incomplete_ledger():
    with pytest.raises(DataError, match='store code'):
        parse_ledger(ledger(ISSUE, CASH), 'S10')
    with pytest.raises(DataError, match='incomplete'):
        parse_ledger(ledger(ISSUE).split('Total')[0], 'S1')


@pytest.mark.parametrize('transactions', [
    [ISSUE, ISSUE], [ISSUE, CASH, CASH], [CASH],
    [ISSUE, ('22 Dec 2026', 'Invoice Reversal', 'I1', '', 'Load Form Settlement', '1200')],
    [ISSUE, ('23 Dec 2026', 'Cash', 'CN1', 'I1', 'Payment Collection', '1200')],
    [ISSUE, ('22 Dec 2026', 'Cash', 'CN1', '', 'Load Form Settlement', '1200')],
])
def test_uncertain_payments_require_review(transactions):
    with pytest.raises(DataError):
        match_payment(parse_ledger(ledger(*transactions), 'S1'), 'I1', True)

"""Read-only Payment Collection lookups scoped to one batch."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re

from bs4 import BeautifulSoup

from ..domain import DataError, normalize
from .commercial import report_decimal


@dataclass(frozen=True)
class Payment:
    amount: Decimal
    received: Decimal
    reference: str = ''
    date: str = ''

    @property
    def outstanding(self):
        return self.amount - self.received


def parse_ledger(html, code):
    soup = BeautifulSoup(html, 'html.parser')
    rows = [[normalize(c.get_text(' ', strip=True)) for c in tr.find_all(['td', 'th'], recursive=False)]
            for tr in soup.select('tr') if not tr.find('table')]
    if (len(rows) < 3 or len(rows[0]) != 11 or rows[0][1] != 'Store'
            or rows[0][3:8] != ['Trans. Date', 'Trans. Type', 'Trans. Reference', 'Ref. Invoice', 'Trans. Received From']
            or rows[0][-1] != 'Trans. Amount' or len(rows[-1]) != 2 or rows[-1][0] != 'Total'):
        raise DataError('Missing or incomplete Salesflo store ledger. Verify Payment Collection.')
    entries = rows[1:-1]
    for row in entries:
        if len(row) != 11 or not re.search(r'\[\s*' + re.escape(code) + r'\s*\]$', row[1]):
            raise DataError('Unexpected ledger entry or store code. Check Payment Collection.')
    return entries


def match_payment(entries, number, settled):
    invoices, payments = [], []
    for row in entries:
        kind, ref, bill, origin = row[4:8]
        if number not in (ref, bill):
            if bill in ('', '-') and kind not in ('Invoice', 'Invoice Reversal'):
                raise DataError('Unallocated store transaction. Verify the invoice payment manually.')
            continue
        if kind == 'Invoice' and ref == bill == number and origin in ('Stock Allocation', 'Load Form Settlement'):
            invoices.append(row)
        elif kind == 'Cash' and origin == 'Load Form Settlement' and bill == number and ref not in ('', '-', number):
            payments.append(row)
        else:
            raise DataError('Reversal, recovery or unclear payment linked to this invoice. Review manually.')
    if len(invoices) != 1 or len(payments) > 1:
        raise DataError('Missing or duplicate invoice or payment in the Salesflo store ledger.')
    amount = -report_decimal(invoices[0][-1])
    if amount <= 0:
        raise DataError('Invalid Salesflo ledger invoice amount.')
    try:
        issued = datetime.strptime(invoices[0][3], '%d %b %Y').date()
    except ValueError:
        raise DataError('Invalid Salesflo ledger invoice date.') from None
    if not payments:
        if not settled:
            raise DataError('No payment found and loadform settlement is unconfirmed. Check Salesflo.')
        return Payment(amount, Decimal(0))
    payment = payments[0]
    received = report_decimal(payment[-1])
    if received <= 0 or received > amount or sum(r[5] == payment[5] for r in entries) != 1:
        raise DataError('Invalid cash amount or repeated payment reference. Review manually.')
    try:
        date = datetime.strptime(payment[3], '%d %b %Y').date()
        if date < issued:
            raise ValueError
    except ValueError:
        raise DataError('Invalid Salesflo ledger transaction date.') from None
    return Payment(amount, received, payment[5], date.isoformat())


class StoreLedgers:
    def __init__(self, client):
        self.client = client
        self.distributors = None
        self.settlements = None
        self.stores = {}
        self.entries = {}

    def distributor(self, label):
        if self.distributors is None:
            html = self.client._request('POST', {}, {'attribute': '1', 'module': 'Store_Credit_Recovery'},
                                        path='/OB/credit/attributes.php')
            options = BeautifulSoup(html, 'html.parser').select('#loadform option')
            self.distributors = [(normalize(o.get_text(' ', strip=True)), o.get('value', '')) for o in options]
        matches = [value for name, value in self.distributors if name == normalize(label) and value.isdigit()]
        if len(matches) != 1:
            raise DataError('Cannot uniquely match the invoice distributor in Payment Collection.')
        return matches[0]

    def grid(self, module, conditions, **filters):
        form = dict(_search='true' if filters else 'false', rows='100' if filters else '1000', page='1', sord='desc',
                    sidx='StoreId' if filters else '', **filters)
        raw = self.client._request('POST', dict(type='Data', m=module, conditions=conditions), form)
        try:
            data = json.loads(raw)
            if str(data['page']) != '1' or not isinstance(data['rows'], list):
                raise ValueError
            if any(not isinstance(r['cell'], list) for r in data['rows']):
                raise ValueError
            return [r['cell'] for r in data['rows']]
        except (TypeError, KeyError, ValueError):
            raise DataError('Salesflo returned an invalid payment lookup.') from None

    def settled(self, source, today):
        if self.settlements is None:
            self.settlements = self.grid('Distributor_CashSattlement', '')
        load = normalize(source.raw_cells[3])
        if not load or load == '-':
            return False
        matches = [r for r in self.settlements if len(r) == 7 and r[1] == load]
        if len(matches) != 1:
            return False
        try:
            day = datetime.strptime(matches[0][6], '%d %b %Y %I:%M:%S %p').date()
            return datetime.strptime(source.business_date, '%d %b %Y').date() <= day <= today
        except (TypeError, ValueError):
            return False

    def lookup(self, source):
        dist = self.distributor(source.distributor)
        code = source.customer_code
        if (dist, code) not in self.stores:
            rows = self.grid('Store_Credit_Recovery', dist, searchField='StoreCode', searchOper='eq',
                             searchString=code)
            ids = [str(r[0]) for r in rows if len(r) >= 3 and r[2] == code]
            if len(ids) != 1 or not ids[0].isdigit():
                raise DataError('Cannot uniquely match this store in Salesflo Payment Collection.')
            self.stores[dist, code] = ids[0]
        sid = self.stores[dist, code]
        today = datetime.now(timezone(timedelta(hours=5))).date()
        try:
            # Allocation can precede the printed invoice date.
            start = min(datetime.strptime(source.business_date, '%d %b %Y').date(),
                        datetime.strptime(source.created_at, '%d %b %Y %I:%M:%S %p').date()) - timedelta(days=7)
        except ValueError:
            raise DataError('Cannot determine the ledger date range.') from None
        key = dist, sid, code, start, today
        if key not in self.entries:
            form = {'type': 'ViewStoreLedger', 'distid': dist, 'storeid': sid, 'bshow': '1',
                    'from': start.strftime('%B %d, %Y'), 'to': today.strftime('%B %d, %Y')}
            html = self.client._request('POST', {}, form, path='/OB/home/get.php')
            self.entries[key] = parse_ledger(html, code)
        entries = self.entries[key]
        has_cash = any(r[4] == 'Cash' and r[6] == source.invoice_number for r in entries)
        return match_payment(entries, source.invoice_number, has_cash or self.settled(source, today))

"""Read-only Payment Collection lookups scoped to one batch."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from threading import Lock

from bs4 import BeautifulSoup

from ..domain import DataError, RetryableRead, normalize
from .commercial import report_decimal


def settlement_dates(rows, today):
    """Salesflo grid column 5 is the load date. Column 6 is local settlement time."""
    dates = {}
    for row in rows:
        if len(row) != 7 or not isinstance(row[1], str) or not normalize(row[1]):
            raise DataError('Invalid Salesflo loadform settlement row.')
        load = normalize(row[1])
        if load in dates:
            raise DataError('Multiple settlement records for loadform ' + load + '. Check Salesflo.')
        dates[load] = None
        if row[6] is None or (isinstance(row[6], str) and row[6].strip() in ('', '-')):
            continue
        try:
            day = datetime.strptime(row[6].strip(), '%d %b %Y %I:%M:%S %p').date()
        except (AttributeError, ValueError):
            raise DataError('Invalid settlement timestamp for loadform ' + load) from None
        if day <= today:
            dates[load] = day.isoformat()
    return dates


def attach_settlements(sources, dates):
    owners = {}
    for source in sources:
        load = normalize(source.raw_cells[3])
        source.settlement_date = dates.get(load) if load and load != '-' else None
        if not source.settlement_date:
            continue
        if owners.setdefault(load, source.distributor) != source.distributor:
            raise DataError('Loadform matches more than one distributor: ' + load)
        try:
            order = datetime.strptime(source.business_date, '%d %b %Y').date()
        except ValueError:
            raise DataError('Cannot verify order date for ' + source.invoice_number) from None
        if order.isoformat() > source.settlement_date:
            raise DataError('Settlement predates the order for ' + source.invoice_number)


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
        raise RetryableRead('Missing or incomplete Salesflo store ledger. Verify Payment Collection.')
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


class _LedgerCache:
    def __init__(self):
        self.distributors = None
        self.stores = {}
        self.entries = {}
        self.locks = {}
        self.guard = Lock()


class StoreLedgers:
    def __init__(self, client, cache=None):
        self.client = client
        self.cache = cache or _LedgerCache()
        self.stores = self.cache.stores
        self.entries = self.cache.entries

    def for_worker(self, client):
        return StoreLedgers(client, self.cache)

    def distributor(self, label):
        if self.cache.distributors is None:
            html = self.client._request('POST', {}, {'attribute': '1', 'module': 'Store_Credit_Recovery'},
                                        path='/OB/credit/attributes.php')
            options = BeautifulSoup(html, 'html.parser').select('#loadform option')
            if not any(o.get('value', '').isdigit() for o in options):
                if getattr(self.client, 'metrics', None):
                    self.client.metrics.invalid_response('Distributor lookup')
                raise RetryableRead('Distributor lookup returned no usable options.')
            self.cache.distributors = [(normalize(o.get_text(' ', strip=True)), o.get('value', '')) for o in options]
        matches = [value for name, value in self.cache.distributors if name == normalize(label) and value.isdigit()]
        if len(matches) != 1:
            raise DataError('Cannot uniquely match the invoice distributor in Payment Collection.')
        return matches[0]

    def grid(self, module, conditions, *, limit=100, **filters):
        form = dict(_search='true' if filters else 'false', rows=str(limit), page='1', sord='desc',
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
            stage = 'Customer lookup' if module == 'Store_Credit_Recovery' else 'Settlements'
            if getattr(self.client, 'metrics', None):
                self.client.metrics.invalid_response(stage)
            raise RetryableRead(f'{stage} returned an invalid payment lookup. Expected a page of Salesflo rows.') from None

    def settlement_window(self, start=None, end=None):
        # This grid can repeat page one and report 100 records even when it
        # returns thousands. Expand the first page until it covers the range.
        today = datetime.now(timezone(timedelta(hours=5))).date()
        for limit in (1000, 2000, 4000, 8000, 16000):
            rows = self.grid('Distributor_CashSattlement', '', limit=limit)
            dates = settlement_dates(rows, today)
            try:
                opened = {normalize(r[1]): datetime.strptime(r[5], '%Y-%m-%d').date() for r in rows}
            except (TypeError, ValueError):
                raise DataError('Invalid Salesflo loadform creation date.') from None
            if len(rows) < limit or (start and min(opened.values()) < start):
                break
        else:
            raise DataError('Cannot verify complete Salesflo settlement history for this range.')
        selected = {load: day for load, day in dates.items() if day
                    and (not start or day >= start.isoformat()) and (not end or day <= end.isoformat())}
        return selected, min((opened[load] for load in selected), default=None)

    def lookup(self, source):
        code = source.customer_code
        with self.cache.guard:
            dist = self.distributor(source.distributor)
            lock = self.cache.locks.setdefault((dist, code), Lock())
        with lock:
            return self._lookup_store(source, dist, code)

    def _lookup_store(self, source, dist, code):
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
            try:
                self.entries[key] = parse_ledger(html, code)
            except RetryableRead:
                if getattr(self.client, 'metrics', None):
                    self.client.metrics.invalid_response('Customer ledger')
                raise
        entries = self.entries[key]
        return match_payment(entries, source.invoice_number, bool(source.settlement_date))

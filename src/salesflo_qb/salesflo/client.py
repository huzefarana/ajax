from __future__ import annotations

from collections import Counter
import time
import re
from threading import Lock
from dataclasses import asdict, dataclass

import requests

from ..config import Config
from ..domain import DataError, Invoice, RetryableRead, canonical_json, check_fetch_cancelled, digest
from .parsers import SessionExpired, check_login, parse_details, parse_list
from .session_store import save_session, scoped_cookies


def check_saved_session(config_file, origin, stop):
    """Verify invoice access with one small grid page, even for an empty account."""
    try:
        config = Config.read(config_file)
    except DataError as error:
        # Distinguish invalid settings from an unreadable or expired login.
        Config.read(config_file, use_saved_session=False)
        raise SessionExpired('Reconnect Salesflo to renew the saved session.') from error
    if config.origin != origin:
        raise DataError('Salesflo configuration does not match the selected business.')
    if not (config.browser_cookies or config.cookies or
            any(k.lower() in ('cookie', 'authorization') and v for k, v in config.headers.items())):
        raise SessionExpired('Connect Salesflo to sign in.')
    check_fetch_cancelled(stop)
    client = Client(config)
    client.stop = stop
    client.timeout = (4, 6)
    try:
        parse_list(client.list(1, 1), origin, allow_empty_filtered_page=True)
        check_fetch_cancelled(stop)
        client.save_refresh(config_file)
    finally:
        client.close()


class FetchMetrics:
    """Only operation labels, durations and outcomes, in memory for the current fetch."""
    def __init__(self):
        self.lock = Lock()
        self.active = {}
        self.samples = []
        self.retries = 0
        self.invalid = Counter()

    def invalid_response(self, stage):
        with self.lock:
            self.invalid[stage] += 1

    def start(self, worker, stage):
        with self.lock:
            self.active[id(worker)] = stage

    def finish(self, worker, seconds, result):
        with self.lock:
            stage = self.active.pop(id(worker))
            self.samples.append((stage, seconds, result))

    def operations(self):
        with self.lock:
            return ', '.join(sorted(set(self.active.values())))

    def summary(self):
        lines = [f'{len(self.samples)} HTTP attempts, {self.retries} invoice retries']
        for stage in sorted({s for s, _, _ in self.samples}):
            values = [(duration, result) for s, duration, result in self.samples if s == stage]
            durations = [t for t, _ in values]
            counts = Counter(result for _, result in values if result != 'HTTP 200')
            if self.invalid[stage]:
                counts['Unexpected response'] = self.invalid[stage]
            lines.append(f'{stage} — {len(values)} requests, avg {sum(durations)/len(values):.1f}s, '
                         f'max {max(durations):.1f}s')
            if counts:
                lines.append('    ' + ', '.join(f'{name} × {n}' for name, n in counts.items()))
        return '\n'.join(lines)


def _stage(path, params):
    if path == '/OB/invoice_reports/':
        return 'Invoice report'
    if path == '/OB/home/get.php':
        return 'Customer ledger'
    if path == '/OB/credit/attributes.php':
        return 'Distributor lookup'
    if params.get('type') == 'Details':
        return 'Invoice details'
    modules = {'Store_Credit_Recovery': 'Customer lookup', 'Distributor_CashSattlement': 'Settlements'}
    return modules.get(params.get('m'), 'Invoice list')


class _Cooldown:
    """A rate limit on one connection applies to the entire login."""
    def __init__(self):
        self.lock = Lock()
        self.until = 0.0

    def defer(self, seconds):
        with self.lock:
            self.until = max(self.until, time.monotonic() + seconds)


class Client:
    # Salesflo applies search to each page's rows while retaining unfiltered
    # pagination totals. Consumers must sweep all pages, including empty ones.
    filtered_status = 'Serviced'

    def __init__(self, config: Config, *, session=None, pause=time.sleep):
        self.config = config
        self.timeout = config.timeout
        self.session = session or requests.Session()
        self.session.cookies.update(config.cookies)
        for cookie in config.browser_cookies:
            expires = cookie.get('expires', -1)
            self.session.cookies.set_cookie(requests.cookies.create_cookie(
                name=cookie['name'], value=cookie['value'], domain=cookie['domain'], path=cookie['path'],
                secure=cookie.get('secure', False), expires=int(expires) if expires > 0 else None,
                rest={'HttpOnly': None} if cookie.get('httpOnly') else {}))
        self.session.headers.update(config.headers)
        self.pause = pause
        self.last_request = None
        self.stop = None
        self.ledgers = None
        self.cooldown = _Cooldown()
        self.metrics = None
        self.defer_retries = False

    def invoice_worker(self):
        # Snapshot cookies after settlement discovery, before starting threads.
        worker = Client(self.config, pause=self.pause)
        worker.session.cookies = self.session.cookies.copy()
        worker.stop = self.stop
        worker.timeout = self.timeout
        worker.cooldown = self.cooldown
        worker.metrics = self.metrics
        worker.defer_retries = self.defer_retries
        worker.ledgers = self._store_ledgers().for_worker(worker)
        return worker

    def _pause(self, seconds):
        if self.stop is None:
            self.pause(seconds)
        else:
            self.stop.wait(seconds)
            check_fetch_cancelled(self.stop)

    def close(self):
        self.session.close()

    def save_refresh(self, config_file):
        # Legacy configurations may rely on explicit headers. Only refresh
        # sessions originally exported by the browser sign-in flow.
        if not self.config.browser_cookies:
            return
        cookies = scoped_cookies([
            dict(name=c.name, value=c.value, domain=c.domain, path=c.path,
                 secure=c.secure, expires=c.expires if c.expires is not None else -1,
                 httpOnly=c.has_nonstandard_attr('HttpOnly'))
            for c in self.session.cookies
        ], self.config.origin)
        if cookies == self.config.browser_cookies:
            return
        # A separate sign-in may have replaced the session during this batch.
        if Config.read(config_file) != self.config:
            raise DataError('The saved Salesflo session changed during this operation.')
        save_session(config_file, self.config.origin, cookies)
        self.config.browser_cookies = cookies

    def _request(self, method: str, params: dict, form: dict | None = None, *, path="/OB/grid/") -> str:
        # Only these known endpoints are called. POST is a read operation here,
        # conditional on the locally confirmed Request Method.
        if path == '/OB/credit/attributes.php':
            if method != 'POST' or params or form != {'attribute': '1', 'module': 'Store_Credit_Recovery'}:
                raise DataError('Unsupported Salesflo payment lookup')
        elif path == '/OB/home/get.php':
            if (method != 'POST' or params or not form or form.get('type') != 'ViewStoreLedger'
                    or set(form) != {'type', 'distid', 'storeid', 'from', 'to', 'bshow'}):
                raise DataError('Unsupported Salesflo ledger lookup')
        elif path not in ("/OB/grid/", "/OB/invoice_reports/"):
            raise DataError("Unsupported Salesflo read endpoint")
        stage = _stage(path, params)
        # Invoice fetches get one separate retry pass. Discovery and import
        # still use bounded inline retries because there is no later pass.
        attempts = 1 if self.defer_retries else 3
        started = time.monotonic()
        for attempt in range(attempts):
            check_fetch_cancelled(self.stop)
            if self.last_request is not None:
                self._pause(max(0.0, 0.3 - (time.monotonic() - self.last_request)))
            deadline = self.cooldown.until
            while (remaining := deadline - time.monotonic()) > 0:
                self._pause(remaining)
                if self.cooldown.until == deadline:
                    break
                deadline = self.cooldown.until
            self.last_request = time.monotonic()
            response = None
            try:
                query = dict(params)
                if method == "GET":
                    query.update(form or {})
                outcome = 'Request error'
                if self.metrics:
                    self.metrics.start(self, stage)
                try:
                    response = self.session.request(method, self.config.origin + path, params=query,
                                                    data=form if method == "POST" else None,
                                                    timeout=self.timeout, verify=True, allow_redirects=False)
                    outcome = f'HTTP {response.status_code}'
                except requests.exceptions.SSLError:
                    outcome = 'TLS verification failed'
                    raise
                except (requests.Timeout, requests.ConnectionError) as exc:
                    # requests can wrap a timeout while downloading the body
                    # in ConnectionError. Inspect types only, never exception text.
                    from urllib3.exceptions import ReadTimeoutError
                    outcome = ('Connection timeout' if isinstance(exc, requests.ConnectTimeout)
                               else 'Read timeout' if isinstance(exc, requests.ReadTimeout) or
                               any(isinstance(arg, ReadTimeoutError) for arg in exc.args)
                               else 'Timeout' if isinstance(exc, requests.Timeout) else 'Connection failure')
                    raise
                finally:
                    if self.metrics:
                        self.metrics.finish(self, time.monotonic() - self.last_request, outcome)
                check_fetch_cancelled(self.stop)
                if 300 <= response.status_code < 400 or response.status_code in (401, 403):
                    raise SessionExpired("Salesflo authentication redirect/denial; renew session locally")
                if response.status_code in (429, 500, 502, 503, 504):
                    if response.status_code == 429:
                        retry = getattr(response, 'headers', {}).get('Retry-After', '')
                        delay = int(retry) if retry.isdecimal() and len(retry) <= 5 else 0
                        self.cooldown.defer(max(2 ** attempt, delay))
                        if attempt + 1 == attempts:
                            raise RetryableRead(f'{stage}: rate limited (HTTP 429).')
                        continue
                    if attempt + 1 < attempts:
                        self._pause(2 ** attempt)
                        continue
                    raise RetryableRead(f'{stage}: {outcome} after {attempts} attempt(s).')
                if response.status_code != 200:
                    raise DataError(f"{stage}: Salesflo returned HTTP {response.status_code}")
                text = response.text
                check_login(text)
                if self.defer_retries and stage in ('Invoice details', 'Invoice report', 'Customer ledger'):
                    if not re.search(r'<table\b', text, re.I) or not re.search(r'</table\s*>', text, re.I):
                        if self.metrics:
                            self.metrics.invalid_response(stage)
                        raise RetryableRead(f'{stage}: missing or incomplete HTML table.')
                return text
            except requests.exceptions.SSLError:
                raise DataError(f"{stage}: Salesflo TLS verification failed") from None
            except (requests.Timeout, requests.ConnectionError):
                check_fetch_cancelled(self.stop)
                if attempt + 1 == attempts:
                    raise RetryableRead(f'{stage}: {outcome} after {attempts} attempt(s) '
                                        f'({time.monotonic() - started:.1f}s).') from None
                self._pause(2 ** attempt)
            except requests.RequestException:
                raise RetryableRead(f'{stage}: request failed or response incomplete.') from None
            finally:
                if response is not None:
                    response.close()
        raise DataError("Request exhausted retries")

    def list(self, page: int, rows: int):
        return self._request(self.config.list_method,
                             {"type": "Data", "m": "Distributor_Invoices", "conditions": ""},
                             {"_search": "true", "searchField": "InvoiceStatus", "searchOper": "eq",
                              "searchString": "Serviced", "filters": "",
                              "nd": str(int(time.time() * 1000)), "rows": str(rows),
                              "page": str(page), "sidx": "InvoiceId", "sord": "desc"})

    def details(self, source_id: str):
        return self._request(self.config.detail_method,
                             {"type": "Details", "m": "Distributor_Invoices", "action": "ViewRecord", "id": source_id})

    def _store_ledgers(self):
        from .payments import StoreLedgers
        if self.ledgers is None:
            self.ledgers = StoreLedgers(self)
        return self.ledgers

    def settlement_dates(self):
        return self.settlement_window()[0]

    def settlement_window(self, start=None, end=None):
        return self._store_ledgers().settlement_window(start, end)

    def payment(self, source):
        return self._store_ledgers().lookup(source)

    def invoice_report(self, source_id: str):
        if not re.fullmatch(r"\d+", source_id):
            raise DataError("Invoice report requires a numeric source ID discovered in the list")
        return self._request("GET", {"reporttype": "OrderingInvoicingReports", "report": "InvoiceReport",
                                     "id": source_id, "reports_access": "true"}, path="/OB/invoice_reports/")


@dataclass
class CollectionResult:
    discovered: int
    detail_failures: int
    complete: bool


def collect(client: Client, store, *, max_pages=1000, max_invoices=100000, rows=100, reconciliation_passes=3,
            settlements=None):
    if min(max_pages, max_invoices, rows, reconciliation_passes) < 1:
        raise DataError("Collection limits must be positive")
    found = {}
    fingerprints = set()
    expected_records = 0
    status_filtered = getattr(client, 'filtered_status', None) == 'Serviced'
    with store.run() as run_id:
        def fetch_page(number):
            nonlocal expected_records
            raw = client.list(number, rows)
            page = parse_list(raw, client.config.origin, allow_empty_filtered_page=status_filtered)
            if page.number != number:
                raise DataError("Pagination repeated or returned the wrong page")
            if settlements is not None:
                from .payments import attach_settlements
                attach_settlements(page.invoices, settlements)
            if page.total > max_pages:
                # Preserve this page's discovered records before stopping safely.
                over_limit = True
            else:
                over_limit = False
            for source in page.invoices:
                if source.key not in found and len(found) >= max_invoices:
                    raise DataError("Invoice collection limit reached; run incomplete")
                if source.status.casefold() == 'serviced' and (settlements is None or source.settlement_date):
                    store.discover(source, raw)
                found[source.key] = source
            expected_records = max(expected_records, page.records)
            if over_limit:
                raise DataError("Page collection limit reached; run incomplete")
            return page

        def content_fingerprint(page):
            return tuple((s.key, digest(canonical_json(asdict(s)))) for s in page.invoices)

        first = fetch_page(1)
        fingerprint = content_fingerprint(first)
        fingerprints.add(tuple(s.key for s in first.invoices))
        target = first.total
        number = 2
        while number <= target:
            page = fetch_page(number)
            fp = tuple(s.key for s in page.invoices)
            if fp and fp in fingerprints:
                raise DataError("Repeated page contents; pagination loop; run incomplete")
            fingerprints.add(fp)
            target = max(target, page.total)
            number += 1
        # Bounded leading-page reconciliation also sweeps again when the leading
        # page changes, so a burst of new records cannot silently skip shifted rows.
        stable = False
        for _ in range(reconciliation_passes):
            leading = fetch_page(1)
            next_fp = content_fingerprint(leading)
            if next_fp == fingerprint and leading.total == target:
                stable = True
                break
            fingerprint = next_fp
            target = leading.total
            sweep_fingerprints = {tuple(s.key for s in leading.invoices)}
            for number in range(2, target + 1):
                page = fetch_page(number)
                fp = tuple(s.key for s in page.invoices)
                if fp and fp in sweep_fingerprints:
                    raise DataError("Repeated page contents during reconciliation; run incomplete")
                sweep_fingerprints.add(fp)
        if not stable or (not status_filtered and len(found) < expected_records):
            raise DataError("List did not stabilize or record count is incomplete; rerun collection")
        failures = 0
        for source in found.values():
            if source.status.casefold() != 'serviced' or (settlements is not None and not source.settlement_date):
                continue
            try:
                raw = client.details(source.source_id)
                # Preserve the response even if parsing fails; old detail must not
                # remain available as current data after a failed refresh.
                try:
                    details = parse_details(raw)
                except DataError:
                    store.save(Invoice(source, None), detail_raw=raw)
                    raise
                store.save(Invoice(source, details), detail_raw=raw)
            except SessionExpired:
                store.save(Invoice(source, None))
                raise
            except DataError:
                store.save(Invoice(source, None))
                failures += 1
        if failures:
            with store.db:
                store.db.execute("UPDATE sync_runs SET detail=? WHERE id=?", (f"{failures} invoices missing parsed details", run_id))
            raise DataError(f"Collection incomplete: {failures} invoice detail requests/parses failed; successful invoices retained")
    return CollectionResult(sum(1 for s in found.values() if s.status.casefold() == 'serviced'
                                and (settlements is None or s.settlement_date)), 0, True)

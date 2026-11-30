from __future__ import annotations

import time
import re
from dataclasses import asdict, dataclass

import requests

from ..config import Config
from ..domain import DataError, Invoice, canonical_json, check_fetch_cancelled, digest
from .parsers import SessionExpired, check_login, parse_details, parse_list


class Client:
    # Salesflo applies search to each page's rows while retaining unfiltered
    # pagination totals. Consumers must sweep all pages, including empty ones.
    filtered_status = 'Serviced'

    def __init__(self, config: Config, *, session=None, pause=time.sleep):
        self.config = config
        self.session = session or requests.Session()
        self.session.cookies.update(config.cookies)
        for cookie in config.browser_cookies:
            expires = cookie.get('expires', -1)
            self.session.cookies.set_cookie(requests.cookies.create_cookie(
                name=cookie['name'], value=cookie['value'], domain=cookie['domain'], path=cookie['path'],
                secure=cookie.get('secure', False), expires=int(expires) if expires > 0 else None,
                rest={'HttpOnly': cookie.get('httpOnly', False)}))
        self.session.headers.update(config.headers)
        self.pause = pause
        self.last_request = None
        self.stop = None

    def _pause(self, seconds):
        if self.stop is None:
            self.pause(seconds)
        else:
            self.stop.wait(seconds)
            check_fetch_cancelled(self.stop)

    def close(self):
        self.session.close()

    def _request(self, method: str, params: dict, form: dict | None = None, *, path="/OB/grid/") -> str:
        # Only these known endpoints are called. POST is a read operation here,
        # conditional on the locally confirmed Request Method.
        if path not in ("/OB/grid/", "/OB/invoice_reports/"):
            raise DataError("Unsupported Salesflo read endpoint")
        for attempt in range(3):
            check_fetch_cancelled(self.stop)
            if self.last_request is not None:
                self._pause(max(0.0, 0.3 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            response = None
            try:
                query = dict(params)
                if method == "GET":
                    query.update(form or {})
                response = self.session.request(method, self.config.origin + path, params=query,
                                                data=form if method == "POST" else None,
                                                timeout=self.config.timeout, verify=True, allow_redirects=False)
                check_fetch_cancelled(self.stop)
                if 300 <= response.status_code < 400 or response.status_code in (401, 403):
                    raise SessionExpired("Salesflo authentication redirect/denial; renew session locally")
                if response.status_code in (429, 500, 502, 503, 504):
                    if attempt < 2:
                        self._pause(2 ** attempt)
                        continue
                    raise DataError("Salesflo transient failures exhausted bounded retries")
                if response.status_code != 200:
                    raise DataError(f"Salesflo returned HTTP {response.status_code}")
                text = response.text
                check_login(text)
                return text
            except requests.exceptions.SSLError:
                raise DataError("Salesflo TLS verification failed") from None
            except (requests.Timeout, requests.ConnectionError):
                check_fetch_cancelled(self.stop)
                if attempt == 2:
                    raise DataError("Salesflo request failed after bounded retries; session values redacted") from None
                self._pause(2 ** attempt)
            except requests.RequestException:
                raise DataError("Salesflo request failed; session values redacted") from None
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


def collect(client: Client, store, *, max_pages=1000, max_invoices=100000, rows=100, reconciliation_passes=3):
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
            if page.total > max_pages:
                # Preserve this page's discovered records before stopping safely.
                over_limit = True
            else:
                over_limit = False
            for source in page.invoices:
                if source.key not in found and len(found) >= max_invoices:
                    raise DataError("Invoice collection limit reached; run incomplete")
                if source.status.casefold() == 'serviced':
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
            if source.status.casefold() != 'serviced':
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
    return CollectionResult(sum(s.status.casefold() == 'serviced' for s in found.values()), 0, True)

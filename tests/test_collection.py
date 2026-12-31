import copy
import json
from types import SimpleNamespace
from threading import Event

import pytest
import requests

from salesflo_qb.config import Config
from salesflo_qb.domain import DataError, FetchCancelled
from salesflo_qb.salesflo.client import Client, collect
from salesflo_qb.salesflo.parsers import SessionExpired


@pytest.mark.parametrize('timeout', [False, True])
def test_fetch_cancellation_prevents_http_retries_and_closes_response(monkeypatch, timeout):
    stop = Event()
    session = requests.Session()
    calls, closed = [], []
    def request(*args, **kwargs):
        calls.append(True)
        stop.set()
        if timeout:
            raise requests.Timeout()
        return SimpleNamespace(status_code=503, close=lambda: closed.append(True))
    monkeypatch.setattr(session, 'request', request)
    client = Client(Config('https://synthetic.invalid', 'POST', 'GET', {}, {}), session=session)
    client.stop = stop
    try:
        with pytest.raises(FetchCancelled):
            client.list(1, 100)
        assert len(calls) == 1
        assert bool(closed) == (not timeout)
    finally:
        client.close()


def make_page(list_text, ids, number=1, total=1, records=None):
    template = json.loads(list_text)["rows"][0]
    rows = []
    for identity in ids:
        row = copy.deepcopy(template)
        row["id"] = str(identity)
        row["cell"][0] = str(identity)
        row["cell"][11] = "Serviced"
        rows.append(row)
    return json.dumps({"page": number, "total": total, "records": len(ids) if records is None else records, "rows": rows})


class ScriptedClient:
    config = SimpleNamespace(origin="https://synthetic.invalid")

    def __init__(self, pages, details):
        self.pages = iter(pages)
        self.html = details
        self.ids = []

    def list(self, page, rows):
        expected, value = next(self.pages)
        assert expected == page
        return value

    def details(self, source_id):
        self.ids.append(source_id)
        return self.html


def test_multi_page_duplicate_ids_and_two_safe_collection_runs(store, list_text, detail_text):
    pages = [(1, make_page(list_text, [3, 2], 1, 2, 3)),
             (2, make_page(list_text, [2, 1], 2, 2, 3)),
             (1, make_page(list_text, [3, 2], 1, 2, 3))]
    for _ in range(2):
        client = ScriptedClient(pages, detail_text)
        result = collect(client, store)
        assert result.complete and result.discovered == 3
        assert set(client.ids) == {"1", "2", "3"}
    assert len(store.invoices()) == 3
    assert all(i.source.business_date == "11 Nov 2026" and i.source.created_at.startswith("13 Nov") for i in store.invoices())


def test_new_leading_records_trigger_bounded_resweep(store, list_text, detail_text):
    client = ScriptedClient([
        (1, make_page(list_text, [3, 2], 1, 2, 3)),
        (2, make_page(list_text, [1], 2, 2, 3)),
        (1, make_page(list_text, [5, 4], 1, 3, 5)),
        (2, make_page(list_text, [3, 2], 2, 3, 5)),
        (3, make_page(list_text, [1], 3, 3, 5)),
        (1, make_page(list_text, [5, 4], 1, 3, 5)),
    ], detail_text)
    assert collect(client, store).discovered == 5
    assert len(store.invoices()) == 5


def test_empty_list_is_valid(store, list_text, detail_text):
    empty = make_page(list_text, [], total=0, records=0)
    result = collect(ScriptedClient([(1, empty), (1, empty)], detail_text), store)
    assert result.discovered == 0


def test_loop_persists_discovery_and_marks_run_incomplete(store, list_text, detail_text):
    client = ScriptedClient([(1, make_page(list_text, [3, 2], 1, 2, 4)),
                             (2, make_page(list_text, [3, 2], 2, 2, 4))], detail_text)
    with pytest.raises(DataError, match="loop"):
        collect(client, store)
    assert len(store.invoices()) == 2
    assert store.db.execute("SELECT status FROM sync_runs").fetchone()[0] == "incomplete"
    assert client.ids == []


def test_page_limit_preserves_first_page(store, list_text, detail_text):
    client = ScriptedClient([(1, make_page(list_text, [1], 1, 50, 50))], detail_text)
    with pytest.raises(DataError, match="limit"):
        collect(client, store, max_pages=2)
    assert len(store.invoices()) == 1


def test_wrong_page_number_and_inconsistent_record_count(store, list_text, detail_text):
    bad = ScriptedClient([(1, make_page(list_text, [1], 2, 2, 1))], detail_text)
    with pytest.raises(DataError, match="wrong page"):
        collect(bad, store)
    first = make_page(list_text, [1], 1, 1, 5)
    with pytest.raises(DataError, match="record count"):
        collect(ScriptedClient([(1, first), (1, first)], detail_text), store)


def test_detail_failure_keeps_other_invoices_and_raw_response(store, list_text, detail_text):
    page = make_page(list_text, [1, 2])
    client = ScriptedClient([(1, page), (1, page)], detail_text)
    client.details = lambda identity: "<div>Unexpected layout</div>" if identity == "1" else detail_text
    with pytest.raises(DataError, match="1 invoice detail"):
        collect(client, store)
    assert sum(i.details is not None for i in store.invoices()) == 1
    assert store.db.execute("SELECT COUNT(*) FROM raw_responses WHERE kind='detail'").fetchone()[0] == 2


class Response:
    def __init__(self, status=200, text="{}"):
        self.status_code = status
        self.text = text
        self.closed = False

    def close(self):
        self.closed = True


class Session:
    def __init__(self, responses):
        self.cookies, self.headers = {}, {}
        self.responses = iter(responses)
        self.calls = []

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.mark.parametrize('exception,reason', [
    (requests.ReadTimeout, 'Read timeout'), (requests.ConnectTimeout, 'Connection timeout'),
    (requests.ConnectionError, 'Connection failure')])
def test_fetch_telemetry_no_secrets_or_inline_retries(exception, reason):
    from salesflo_qb.salesflo.client import FetchMetrics
    from salesflo_qb.domain import RetryableRead
    client, session = make_client([exception('Cookie: SECRET'), Response()])
    client.metrics = FetchMetrics()
    client.defer_retries = True
    with pytest.raises(RetryableRead) as caught:
        client.invoice_report('123')
    assert len(session.calls) == 1
    for text in (str(caught.value), client.metrics.summary()):
        assert reason in text and 'Invoice report' in text
        assert 'SECRET' not in text
    assert not client.metrics.operations()


@pytest.mark.parametrize('operation,stage', [
    (lambda client: client.details('1'), 'Invoice details'),
    (lambda client: client.invoice_report('1'), 'Invoice report'),
    (lambda client: client._store_ledgers().grid('Store_Credit_Recovery', '1'), 'Customer lookup'),
])
def test_fetch_malformed_response_is_retryable_and_redacted(operation, stage):
    from salesflo_qb.salesflo.client import FetchMetrics
    from salesflo_qb.domain import RetryableRead
    client, session = make_client([Response(200, '<html>SECRET<table>')])
    client.metrics = FetchMetrics()
    client.defer_retries = True
    with pytest.raises(RetryableRead, match=stage):
        operation(client)
    assert 'Unexpected response' in client.metrics.summary()
    assert 'SECRET' not in client.metrics.summary()
    assert len(session.calls) == 1


def test_rate_limit_shared_across_invoice_workers():
    limited = Response(429)
    limited.headers = {'Retry-After': '5'}
    client, _ = make_client([limited, Response()])
    worker = client.invoice_worker()
    pauses = []
    worker.pause = pauses.append
    worker.session.request = lambda *args, **kwargs: Response()
    try:
        client.details('1')
        worker.details('2')
        assert 4 < pauses[0] <= 5
    finally:
        worker.close()


def make_client(responses, list_method="POST"):
    session = Session(responses)
    config = Config("https://synthetic.invalid", list_method, "GET", {"session": "SECRET"}, {"X-CSRF": "SECRET"})
    return Client(config, session=session, pause=lambda _: None), session


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_confirmed_methods_timeout_tls_and_no_redirects(method):
    response = Response()
    client, session = make_client([response], method)
    client.list(2, 20)
    args, kwargs = session.calls[0]
    assert args[0] == method
    assert kwargs["verify"] is True and kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == (10, 30)
    assert (kwargs["data"] if method == "POST" else kwargs["params"])["page"] == "2"
    form = kwargs['data'] if method == 'POST' else kwargs['params']
    assert (form['_search'], form['searchField'], form['searchOper'], form['searchString']) == ('true', 'InvoiceStatus', 'eq', 'Serviced')
    assert response.closed


def test_serviced_search_sweeps_empty_pages_with_unfiltered_totals(store, list_text, detail_text):
    from salesflo_qb.invoice_preview import list_sources
    pages = [(1, make_page(list_text, [1], 1, 3, 60)),
             (2, make_page(list_text, [], 2, 3, 60)),
             (3, make_page(list_text, [3], 3, 3, 60))]
    class FilteredClient(ScriptedClient):
        filtered_status = 'Serviced'
    sources, hashes = list_sources(FilteredClient(pages, detail_text), rows=20)
    assert [s.source_id for s in sources] == ['1', '3']
    assert len(hashes) == 3
    client = FilteredClient(pages + [pages[0]], detail_text)
    result = collect(client, store, rows=20)
    assert result.discovered == 2
    assert client.ids == ['1', '3']


@pytest.mark.parametrize("response", [Response(302), Response(401), Response(200, '<input type="password">')])
def test_http_authentication_failure_is_explicit(response):
    client, session = make_client([response])
    with pytest.raises(SessionExpired):
        client.list(1, 20)
    assert len(session.calls) == 1


def test_transient_retry_is_bounded_and_errors_redacted():
    client, session = make_client([Response(503), requests.Timeout("Cookie: SECRET"), Response(200, "ok")])
    assert client.list(1, 20) == "ok"
    assert len(session.calls) == 3
    client, session = make_client([requests.ConnectionError("Cookie: SECRET")] * 3)
    with pytest.raises(DataError) as caught:
        client.list(1, 20)
    assert "SECRET" not in str(caught.value)
    assert len(session.calls) == 3


def test_config_requires_explicit_methods_and_never_echoes_secrets(tmp_path):
    path = tmp_path / "config.local.json"
    path.write_text(json.dumps({"cookies": {"session": "SECRET"}}))
    with pytest.raises(DataError) as caught:
        Config.read(path)
    assert "SECRET" not in str(caught.value)
    path.write_text(json.dumps({"list_method": "POST", "detail_method": "GET", "headers": {"Host": "evil"}}))
    with pytest.raises(DataError):
        Config.read(path)


def test_commercial_report_uses_confirmed_get_endpoint_with_safe_transport():
    client, session = make_client([Response(200, '<table id="report"></table>')])
    client.invoice_report('123')
    args, kwargs = session.calls[0]
    assert args == ('GET', 'https://synthetic.invalid/OB/invoice_reports/')
    assert kwargs['params'] == {'reporttype': 'OrderingInvoicingReports', 'report': 'InvoiceReport',
                                'id': '123', 'reports_access': 'true'}
    assert kwargs['verify'] and not kwargs['allow_redirects']
    with pytest.raises(DataError): client.invoice_report('../other')


def test_plain_text_unauthorized_session_is_reported_as_auth_failure():
    client, session = make_client([Response(200, 'Unauthorized Access')])
    with pytest.raises(SessionExpired): client.invoice_report('123')


def test_changing_payload_with_same_ids_requires_reconciliation(store, list_text, detail_text):
    first = make_page(list_text, [1])
    changed = json.loads(first)
    changed["rows"][0]["cell"][10] = "3000.00000001"
    changed = json.dumps(changed)
    client = ScriptedClient([(1, first), (1, changed), (1, changed)], detail_text)
    collect(client, store)
    assert store.invoices()[0].source.amount_raw == "3000.00000001"


def test_failed_refresh_invalidates_prior_parsed_details(store, invoice, list_text, detail_text):
    store.save(invoice)
    first = make_page(list_text, [9000001])
    client = ScriptedClient([(1, first), (1, first)], detail_text)
    def failed(identity):
        raise DataError("Transient read exhausted retries")
    client.details = failed
    with pytest.raises(DataError, match="detail requests"):
        collect(client, store)
    assert store.invoices()[0].details is None

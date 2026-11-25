from pathlib import Path

import pytest

from salesflo_qb.domain import Invoice
from salesflo_qb.salesflo.parsers import parse_details, parse_list
from salesflo_qb.storage import Store


FIXTURES = Path(__file__).resolve().parents[1] / "src" / "salesflo_qb" / "fixtures"


@pytest.fixture(autouse=True)
def isolate_runtime_data(tmp_path, monkeypatch):
    # Never let a test read or replace the real user's AppData/session ledger.
    monkeypatch.setenv('SALESFLO_QB_DATA_DIR', str(tmp_path / 'app-data'))


@pytest.fixture
def list_text():
    return (FIXTURES / "synthetic_list.json").read_text(encoding="utf-8")


@pytest.fixture
def detail_text():
    return (FIXTURES / "9000001.html").read_text(encoding="utf-8")


@pytest.fixture
def invoice(list_text, detail_text):
    return Invoice(parse_list(list_text, "https://synthetic.invalid").invoices[0], parse_details(detail_text))


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "data" / "test.sqlite3") as value:
        yield value

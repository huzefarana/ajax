import pytest

from salesflo_qb.domain import DataError
from salesflo_qb.quickbooks.base import Transaction
from salesflo_qb.quickbooks.fake import FakeAdapter
from salesflo_qb.sync import simulate_post


def test_success_repeated_does_not_create_again(store, invoice):
    store.save(invoice)
    adapter = FakeAdapter()
    assert simulate_post(store, invoice, adapter).startswith("FAKE-TXN")
    assert simulate_post(store, invoice, adapter).startswith("FAKE-TXN")
    assert adapter.add_calls == 1
    assert store.state("FAKE:" + adapter.company_identity, invoice.source.key)["state"] == "imported"
    assert store.state(adapter.company_identity, invoice.source.key) is None


def test_known_failure_can_be_retried(store, invoice):
    store.save(invoice)
    adapter = FakeAdapter(mode="failure")
    assert simulate_post(store, invoice, adapter) is None
    assert store.state("FAKE:" + adapter.company_identity, invoice.source.key)["state"] == "failed"
    adapter.mode = "success"
    assert simulate_post(store, invoice, adapter)


def test_success_with_lost_response_reconciles_before_retry(store, invoice):
    store.save(invoice)
    adapter = FakeAdapter(mode="lost_response")
    assert simulate_post(store, invoice, adapter) is None
    assert store.state("FAKE:" + adapter.company_identity, invoice.source.key)["state"] == "outcome_unknown"
    assert simulate_post(store, invoice, adapter) == "FAKE-TXN-1"
    assert adapter.add_calls == 1


def test_crash_after_posting_state_queries_target_before_create(store, invoice):
    store.save(invoice)
    adapter = FakeAdapter()
    company = "FAKE:" + adapter.company_identity
    store.transition(company, invoice, "ready")
    store.transition(company, invoice, "posting")
    adapter.add(invoice.source.key, {})
    assert simulate_post(store, invoice, adapter) == "FAKE-TXN-1"
    assert adapter.add_calls == 1


def test_unknown_without_match_is_blocked(store, invoice):
    store.save(invoice)
    adapter = FakeAdapter()
    company = "FAKE:" + adapter.company_identity
    store.transition(company, invoice, "ready")
    store.transition(company, invoice, "posting")
    with pytest.raises(DataError, match="Uncertain"):
        simulate_post(store, invoice, adapter)
    assert adapter.add_calls == 0


def test_ambiguous_lookup_blocks_and_real_adapter_is_rejected(store, invoice):
    store.save(invoice)
    adapter = FakeAdapter()
    adapter.transactions.extend([Transaction("FAKE-1", "1", invoice.source.key), Transaction("FAKE-2", "1", invoice.source.key)])
    with pytest.raises(DataError, match="Ambiguous"):
        simulate_post(store, invoice, adapter)
    with pytest.raises(DataError, match="Only"):
        simulate_post(store, invoice, object())
    assert adapter.add_calls == 0

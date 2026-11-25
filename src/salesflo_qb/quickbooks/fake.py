from .base import OutcomeUnknown, Transaction, WriteFailed


class FakeAdapter:
    """Test simulation only. No COM imports, company-file access or network."""

    is_fake = True

    def __init__(self, company_identity="FAKE-TEST-COMPANY", mode="success"):
        self.company_identity = company_identity
        self.mode = mode
        self.transactions = []
        self.add_calls = 0

    def customers(self):
        return [{"ListID": "FAKE-CUSTOMER-1", "name": "Synthetic Customer"}]

    def items(self):
        return [{"ListID": "FAKE-ITEM-1", "name": "Synthetic Item"}]

    def query(self, source_reference):
        return [t for t in self.transactions if t.source_reference == source_reference]

    def reconcile(self, source_reference):
        return self.query(source_reference)

    def add(self, source_reference, payload):
        self.add_calls += 1
        if self.mode == "failure":
            raise WriteFailed("FAKE rejection")
        transaction = Transaction(f"FAKE-TXN-{len(self.transactions) + 1}", "FAKE-EDIT-1", source_reference)
        self.transactions.append(transaction)
        if self.mode == "lost_response":
            raise OutcomeUnknown("FAKE success with lost response")
        return transaction

from dataclasses import dataclass
from typing import Protocol


class WriteFailed(Exception):
    """Known rejection before creation."""


class OutcomeUnknown(Exception):
    """A write may have succeeded; reconcile before any retry."""


@dataclass(frozen=True)
class Transaction:
    txn_id: str
    edit_sequence: str
    source_reference: str


class Adapter(Protocol):
    is_fake: bool
    company_identity: str

    def customers(self) -> list[dict]: ...
    def items(self) -> list[dict]: ...
    def query(self, source_reference: str) -> list[Transaction]: ...
    def add(self, source_reference: str, payload: dict) -> Transaction: ...
    def reconcile(self, source_reference: str) -> list[Transaction]: ...

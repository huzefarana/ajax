from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any


class DataError(ValueError):
    """Invalid or unsupported source data; never silently discard it."""


class RetryableRead(DataError):
    """A Salesflo read failed before reliable invoice evidence was available."""


class FetchCancelled(DataError):
    """The user canceled a fetch; partial results must not be imported."""


def check_fetch_cancelled(stop):
    if stop is not None and stop.is_set():
        raise FetchCancelled('Fetch canceled. Change the dates and fetch again.')


def normalize(value: str) -> str:
    return " ".join(value.split())


def decimal_value(raw: str) -> Decimal:
    # Preserve the raw string separately. Do not guess locale separators/currency.
    if not isinstance(raw, str) or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", raw.strip()):
        raise DataError("Expected a plain decimal numeric string")
    try:
        value = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise DataError("Invalid decimal") from exc
    if not value.is_finite():
        raise DataError("Non-finite decimal")
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass
class Issue:
    code: str
    message: str


@dataclass
class SourceInvoice:
    origin: str
    distributor: str  # Full source label until a stable distributor code is confirmed.
    source_id: str
    invoice_number: str
    customer_name: str
    customer_code: str
    business_date: str
    created_at: str
    amount_raw: str
    status: str
    raw_cells: list[Any]
    issues: list[Issue] = field(default_factory=list)
    settlement_date: str | None = None

    @property
    def amount(self) -> Decimal:
        return decimal_value(self.amount_raw)

    @property
    def key(self) -> str:
        return digest(canonical_json([self.origin, self.distributor, self.source_id]))


@dataclass
class Line:
    sku: str
    description: str
    quantity_raw: str
    price_ex_tax_raw: str
    price_tax_raw: str
    price_with_tax_raw: str
    total_raw: str

    @property
    def quantity(self) -> Decimal:
        return decimal_value(self.quantity_raw)

    @property
    def total(self) -> Decimal:
        return decimal_value(self.total_raw)


@dataclass
class Details:
    metadata: dict[str, str]
    lines: list[Line]
    footer_total_raw: str | None
    issues: list[Issue] = field(default_factory=list)


@dataclass
class Invoice:
    source: SourceInvoice
    details: Details | None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> Invoice:
        source = dict(value["source"])
        source["issues"] = [Issue(**i) for i in source.get("issues", [])]
        detail = value["details"]
        if detail is not None:
            detail = dict(detail)
            detail["lines"] = [Line(**line) for line in detail["lines"]]
            detail["issues"] = [Issue(**i) for i in detail.get("issues", [])]
            detail = Details(**detail)
        return cls(SourceInvoice(**source), detail)

    @property
    def canonical_hash(self) -> str:
        # Settlement is verified separately against QuickBooks TxnDate. Keep
        # historical invoice and loadform fingerprints stable across upgrades.
        payload = self.to_dict()
        payload['source'].pop('settlement_date', None)
        return digest(canonical_json(payload))

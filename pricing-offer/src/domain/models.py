"""Domain models. Plain dataclasses only — no SQLAlchemy/FastAPI/pydantic
types, matching catalog/inventory's own convention."""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum


class Frequency(StrEnum):
    ONE_TIME = "ONE_TIME"
    DAILY = "DAILY"
    ALTERNATE_DAYS = "ALTERNATE_DAYS"

    @property
    def is_subscription(self) -> bool:
        return self != Frequency.ONE_TIME

    @property
    def monthly_occurrences(self) -> int:
        """Billing occurrences per month for a subscription frequency —
        MA-122 §12 left the exact day-count convention to implementation
        time. Daily ≈ 30/month, Alternate Days ≈ 15/month. Not meaningful
        for ONE_TIME — callers must not read this for that frequency."""
        return {Frequency.DAILY: 30, Frequency.ALTERNATE_DAYS: 15}[self]


class SupplyType(StrEnum):
    """MA-158 FR-2 — CGST+SGST within the seller's state, IGST across states."""

    INTRA_STATE = "INTRA_STATE"
    INTER_STATE = "INTER_STATE"


@dataclass
class QuoteLineItem:
    product_id: str
    quantity: int
    frequency: Frequency


@dataclass(frozen=True)
class CatalogProduct:
    """The parts of Catalog's `GET /products/{id}` pricing needs. `hsn_code`/
    `tax_rate` are null for products nobody has classified yet (MA-158 FR-1)."""

    price: float
    name: str
    hsn_code: str | None
    tax_rate: Decimal | None


@dataclass(frozen=True)
class QuoteLine:
    """MA-158 FR-3 — one priced product line, all amounts in paise."""

    product_id: str
    product_name: str
    hsn_code: str | None
    quantity: int
    unit_price_paise: int
    discount_paise: int
    taxable_paise: int
    tax_rate: Decimal
    cgst_paise: int
    sgst_paise: int
    igst_paise: int

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise

    @property
    def total_paise(self) -> int:
        return self.taxable_paise + self.tax_paise


@dataclass(frozen=True)
class FeeLine:
    """MA-158 FR-4 — the delivery fee as a GST-inclusive service line."""

    sac_code: str
    gross_paise: int
    taxable_paise: int
    tax_rate: Decimal
    cgst_paise: int
    sgst_paise: int
    igst_paise: int


@dataclass
class Quote:
    """Cart-level totals across every requested line item. `monthly_estimate`
    is populated only when every line item shares the same subscription
    frequency (the only shape MA-23's mobile screen — this service's only
    real caller today — ever sends: one item, one frequency); a
    mixed-frequency multi-item request leaves it `None` rather than
    guessing which frequency it should represent.

    The float fields are the original MA-122 response contract and keep
    their meaning; MA-158 adds the paise breakdown they are now derived from.
    """

    base_price: float
    tax_amount: float
    tax_rate: float
    delivery_fee: float
    net_payable: float
    monthly_estimate: float | None = None
    net_payable_paise: int = 0
    supply_type: SupplyType | None = None
    place_of_supply_state: str | None = None
    lines: list[QuoteLine] = field(default_factory=list)
    fee_line: FeeLine | None = None

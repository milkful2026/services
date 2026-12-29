"""Domain models. Plain dataclasses / enums only — no SQLAlchemy/FastAPI
types."""

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum


class OrderStatus(StrEnum):
    CREATED = "CREATED"
    CONFIRMED = "CONFIRMED"
    PAYMENT_FAILED = "PAYMENT_FAILED"
    FAILED = "FAILED"
    # MA-143: the sweep gave up (retry budget spent, or past the charge
    # deadline before it could be charged). Terminal; operators act on it.
    NEEDS_ATTENTION = "NEEDS_ATTENTION"
    # MA-144 PD-1: a checkout's order that was never charged and can no
    # longer be delivered. No event: it was never confirmed.
    CANCELLED = "CANCELLED"


# MA-143 failure reasons set by the sweep (orders.failure_reason).
FAILURE_CUTOFF_PASSED = "CUTOFF_PASSED"
FAILURE_SWEEP_EXHAUSTED = "SWEEP_EXHAUSTED"
# MA-154: the customer cancelled a CONFIRMED order before the cut-off.
FAILURE_CUSTOMER_CANCELLED = "CUSTOMER_CANCELLED"
# Cancelled by an admin from the portal (0005_admin_cancel.sql).
FAILURE_ADMIN_CANCELLED = "ADMIN_CANCELLED"


class CancelReason(StrEnum):
    """MA-154 FR-1 — the optional reason a customer gives for cancelling."""

    ORDERED_BY_MISTAKE = "ORDERED_BY_MISTAKE"
    NOT_HOME = "NOT_HOME"
    CHANGED_MIND = "CHANGED_MIND"
    OTHER = "OTHER"


class RefundState(StrEnum):
    """MA-154 `orders.refund_state` — set only on a customer cancel. PENDING
    until Wallet confirms the refund (the sweep finishes it if the request
    couldn't); NOT_REQUIRED for a ₹0 order or when Wallet holds no debit."""

    PENDING = "PENDING"
    REFUNDED = "REFUNDED"
    NOT_REQUIRED = "NOT_REQUIRED"


class ChargeState(StrEnum):
    """MA-143 `orders.charge_state` — set only when the sweep closes an
    order; NULL on every other order. NOT_CHARGED only after a Wallet void
    (MA-142); UNKNOWN until the settle pass (FR-4b) resolves it."""

    NOT_CHARGED = "NOT_CHARGED"
    CHARGED = "CHARGED"
    UNKNOWN = "UNKNOWN"


class OrderSource(StrEnum):
    """MA-136 — SUBSCRIPTION: materialized from SubscriptionOrderDue
    (one product, `subscription_id` set). CHECKOUT: a cart checkout's
    one-time lines (one or more `items`, no subscription)."""

    SUBSCRIPTION = "SUBSCRIPTION"
    CHECKOUT = "CHECKOUT"
    # MA-163: a sale to a B2B customer recorded by an admin. Never charged,
    # swept, published or shown to the customer.
    OFFLINE = "OFFLINE"


class PaymentMethod(StrEnum):
    """MA-163 D4 — how an offline sale was paid. CREDIT means not paid yet."""

    CASH = "CASH"
    UPI = "UPI"
    BANK_TRANSFER = "BANK_TRANSFER"
    CHEQUE = "CHEQUE"
    CREDIT = "CREDIT"


# D4: these methods need a payment reference (UPI txn id, bank ref, cheque no).
REFERENCE_REQUIRED_METHODS = frozenset(
    {PaymentMethod.UPI, PaymentMethod.BANK_TRANSFER, PaymentMethod.CHEQUE}
)


class PaymentStatus(StrEnum):
    """MA-163 D13 — offline sales only."""

    PAID = "PAID"
    UNPAID = "UNPAID"


@dataclass
class OrderItem:
    product_id: str
    quantity: int
    # MA-163: price per unit before GST, set on OFFLINE lines (MA-159 shares it).
    unit_price_paise: int | None = None


@dataclass
class Order:
    id: str
    user_id: str
    # None for a CHECKOUT order — its lines live in `items`.
    subscription_id: str | None
    product_id: str | None
    quantity: int | None
    amount_paise: int
    delivery_date: date
    status: OrderStatus
    failure_reason: str | None = None
    created_at: datetime | None = None
    confirmed_at: datetime | None = None
    source: OrderSource = OrderSource.SUBSCRIPTION
    checkout_id: str | None = None
    items: list[OrderItem] = field(default_factory=list)
    # MA-143 sweep lease / attempt bookkeeping.
    sweep_attempts: int = 0
    claimed_until: datetime | None = None
    claim_owner: str | None = None
    last_sweep_error: str | None = None
    charge_state: ChargeState | None = None
    # MA-154 customer cancel.
    cancel_reason: CancelReason | None = None
    cancelled_at: datetime | None = None
    refund_state: RefundState | None = None
    refunded_at: datetime | None = None
    # Admin cancel (0005_admin_cancel.sql).
    cancelled_by_admin_id: str | None = None
    admin_cancel_note: str | None = None
    # MA-163 offline sale (0006_offline_sales.sql); NULL for other sources.
    sold_by_admin_id: str | None = None
    entered_by_admin_id: str | None = None
    payment_method: PaymentMethod | None = None
    payment_reference: str | None = None
    revision: int | None = None
    payment_status: PaymentStatus | None = None
    settled_via: PaymentMethod | None = None
    settled_reference: str | None = None
    settled_on: date | None = None
    settled_by_admin_id: str | None = None
    settled_at: datetime | None = None
    # Price breakdown captured when the order was priced (0007_order_bill.sql);
    # None for older orders and ones recorded before a price existed.
    # Shape: see domain/bill.py.
    bill: dict | None = None

    @property
    def is_offline(self) -> bool:
        return self.source == OrderSource.OFFLINE

    @property
    def is_customer_cancelled(self) -> bool:
        return (
            self.status == OrderStatus.CANCELLED
            and self.failure_reason == FAILURE_CUSTOMER_CANCELLED
        )

    @property
    def is_admin_cancelled(self) -> bool:
        return (
            self.status == OrderStatus.CANCELLED
            and self.failure_reason == FAILURE_ADMIN_CANCELLED
        )

    def item_list(self) -> list[OrderItem]:
        """Every order as a list of lines — a SUBSCRIPTION order's single
        product/quantity, or a CHECKOUT order's own items."""
        if self.items:
            return self.items
        if self.product_id is not None and self.quantity is not None:
            return [OrderItem(product_id=self.product_id, quantity=self.quantity)]
        return []


@dataclass(frozen=True)
class QuoteLine:
    """One line of Pricing's per-line breakdown (`lines`), in paise."""

    product_id: str
    quantity: int
    unit_price_paise: int
    taxable_paise: int
    tax_rate_percent: float
    tax_paise: int
    total_paise: int


@dataclass
class Quote:
    """Pricing Service's `POST /pricing/quote` response — mirrors
    `cart/src/domain/models.py`'s own `Quote` shape."""

    base_price: float
    tax_amount: float
    tax_rate: float
    delivery_fee: float
    net_payable: float
    monthly_estimate: float | None = None
    discount_amount: float | None = None
    applied_offer_id: str | None = None
    # Empty when Pricing doesn't send `lines` (an older Pricing build).
    lines: list[QuoteLine] = field(default_factory=list)


@dataclass
class OrdersPage:
    items: list[Order]
    next_cursor: str | None


@dataclass
class DebitResult:
    """Wallet Service's `POST /wallet/internal/debit` response, per
    MA-130 FR-1's three-way 200-status contract."""

    status: str  # "DEBITED" | "INSUFFICIENT_BALANCE" | "WALLET_NOT_ACTIVE"
    balance_after_paise: int | None = None


@dataclass(frozen=True)
class DebitLookup:
    """MA-142 — proof that an order was charged: Wallet's lookup, or its
    `409 ALREADY_DEBITED` answer to a void."""

    amount_paise: int
    balance_after_paise: int
    debited_at: datetime


@dataclass(frozen=True)
class Refunded:
    """MA-153 — Wallet credited the order's refund (or replayed one that
    already landed: `replayed=True`)."""

    amount_paise: int
    balance_after_paise: int
    refunded_at: datetime
    replayed: bool = False


@dataclass(frozen=True)
class Voided:
    """MA-142 — Wallet voided the order: no debit for it can ever commit."""

    voided_at: datetime


@dataclass
class AdminOrdersPage:
    """One page of the admin Orders list, newest first."""

    items: list[Order]
    total: int
    page: int
    page_size: int
    # MA-163 FR-10: sum of amount_paise over every matching row; only
    # computed when the list is filtered by payment status.
    total_amount_paise: int | None = None


@dataclass(frozen=True)
class OfflineSaleChange:
    """MA-163: one row of `offline_sale_changes`."""

    order_id: str
    revision: int
    action: str  # EDIT | CANCEL | PAID | UNPAID
    changed_by_admin_id: str
    reason: str
    before: dict
    after: dict
    changed_at: datetime | None = None

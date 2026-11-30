"""Typed domain exceptions. Every exception carries a stable `error_code`
and the HTTP status handlers map it to — never a raw traceback. Mirrors
wallet's `WalletError` base-class pattern exactly.

Two different exception classes intentionally distinguish "the upstream
service is unreachable" (transient — `materialize` must fail closed,
leave the SQS message unacked, and let redelivery retry once the
dependency recovers) from a *definite* answer like "no address on file"
or "product no longer exists" (not transient — retrying changes
nothing, so `materialize` records a terminal `PAYMENT_FAILED` order and
acks the message). Conflating the two would either retry forever on a
fact that will never change, or permanently fail an order because of a
momentary outage."""

from typing import Any


class OrderError(Exception):
    error_code: str = "ORDER_ERROR"
    http_status: int = 500

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class OrderNotFoundError(OrderError):
    error_code = "ORDER_NOT_FOUND"
    http_status = 404


class InvalidCursorError(OrderError):
    error_code = "INVALID_CURSOR"
    http_status = 400


class ServiceUnavailableError(OrderError):
    """DB unreachable — fail closed (never silently return a stale/empty
    result)."""

    error_code = "SERVICE_UNAVAILABLE"
    http_status = 503


class AddressLookupUnavailableError(OrderError):
    """User Service's address-state endpoint unreachable after retries —
    transient. `materialize` must NOT create an order for this attempt;
    the SQS message stays unacked so redelivery retries once User
    Service recovers."""

    error_code = "ADDRESS_LOOKUP_UNAVAILABLE"
    http_status = 503


class PricingUnavailableError(OrderError):
    """Pricing Service unreachable after retries, or answered with
    something this adapter can't use — transient, same posture as
    `AddressLookupUnavailableError`."""

    error_code = "PRICING_UNAVAILABLE"
    http_status = 503


class ProductPricingUnknownError(OrderError):
    """Pricing Service's own `PRODUCT_PRICING_UNKNOWN` (Catalog has no
    such product) — a definite fact, not transient. `materialize` records
    a terminal `PAYMENT_FAILED` order (`reason: PRODUCT_UNAVAILABLE`) and
    acks the message; the subscription itself is not auto-stopped."""

    error_code = "PRODUCT_PRICING_UNKNOWN"
    http_status = 404


class WalletUnavailableError(OrderError):
    """Wallet Service's debit endpoint unreachable after retries (or
    still returning 503 WALLET_PROVISIONING_PENDING after retries) —
    transient. The order stays `CREATED`; the SQS message is left
    unacked so redelivery resumes at the debit step (Wallet's own
    `orderId` idempotency makes a repeated debit call safe)."""

    error_code = "WALLET_UNAVAILABLE"
    http_status = 503


# --- MA-136: cart checkout ---------------------------------------------------
# Each maps 1:1 to an outcome the app handles (MA-137 FR-7). Pre-start
# rejections (400/402/409/422) persist nothing, so retrying with the same
# Idempotency-Key simply re-evaluates.


class ValidationError(OrderError):
    error_code = "VALIDATION_ERROR"
    http_status = 400


class CartEmptyError(OrderError):
    error_code = "CART_EMPTY"
    http_status = 409


class CartChangedError(OrderError):
    """The cart's version moved since the customer reviewed it."""

    error_code = "CART_CHANGED"
    http_status = 409


class CheckoutInProgressError(OrderError):
    """Another checkout for this user is still IN_PROGRESS (a different
    Idempotency-Key) — at most one live checkout per user."""

    error_code = "CHECKOUT_IN_PROGRESS"
    http_status = 409


class PriceChangedError(OrderError):
    error_code = "PRICE_CHANGED"
    http_status = 409


class LineInvalidError(OrderError):
    """`details.lines`: [{lineId, reason}] with reason SLOT_MISSING |
    START_DATE_PAST | PRODUCT_UNAVAILABLE."""

    error_code = "LINE_INVALID"
    http_status = 422


class DeliveryAddressUnknownError(OrderError):
    error_code = "DELIVERY_ADDRESS_UNKNOWN"
    http_status = 422


class InsufficientBalanceError(OrderError):
    """`details`: balancePaise, requiredPaise, shortfallPaise."""

    error_code = "INSUFFICIENT_BALANCE"
    http_status = 402


class WalletNotActiveError(OrderError):
    error_code = "WALLET_NOT_ACTIVE"
    http_status = 403


class DependencyUnavailableError(OrderError):
    """A dependency was unreachable *before* anything was persisted — safe
    to retry with the same key."""

    error_code = "DEPENDENCY_UNAVAILABLE"
    http_status = 503


class CheckoutIncompleteError(OrderError):
    """A dependency failed *after* the checkout started (possibly after the
    charge). The checkout stays IN_PROGRESS; retrying with the same key
    resumes it — never a second charge."""

    error_code = "CHECKOUT_INCOMPLETE"
    http_status = 503


class StoredCheckoutFailureError(OrderError):
    """Replay of a checkout that already ended PAYMENT_FAILED: re-raises
    the exact stored outcome, code and status included."""

    def __init__(
        self, error_code: str, http_status: int, message: str, details: dict | None = None
    ) -> None:
        super().__init__(message, details)
        self.error_code = error_code
        self.http_status = http_status


# Adapter-level failures the checkout maps onto the outcomes above.


class CartUnavailableError(OrderError):
    error_code = "CART_UNAVAILABLE"
    http_status = 503


class CartVersionConflictError(OrderError):
    error_code = "CART_VERSION_CONFLICT"
    http_status = 409


class SubscriptionUnavailableError(OrderError):
    error_code = "SUBSCRIPTION_UNAVAILABLE"
    http_status = 503


class SubscriptionRejectedError(OrderError):
    """Subscription Service gave a definite 4xx for one line (e.g.
    PRODUCT_NOT_ELIGIBLE, INVALID_SCHEDULE) — `reason` is its errorCode."""

    error_code = "SUBSCRIPTION_REJECTED"
    http_status = 422

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason = reason


class WalletBalanceUnavailableError(OrderError):
    error_code = "WALLET_UNAVAILABLE"
    http_status = 503


class DebitVoidedError(OrderError):
    """MA-142 FR-6 — Wallet refused the debit (`409 DEBIT_VOIDED`): another
    worker voided this order while closing it without charge. Never
    retried; the order must not be charged."""

    error_code = "DEBIT_VOIDED"
    http_status = 409


class DebitNotFoundError(OrderError):
    """MA-153 — Wallet has no debit for the order to refund (never charged,
    or voided). A definite answer: never retried; the refund isn't needed."""

    error_code = "DEBIT_NOT_FOUND"
    http_status = 409


class RefundExceedsDebitError(OrderError):
    """MA-153 — the refund would exceed what Wallet debited for the order. A
    data bug, never retried: alarmed and left for support."""

    error_code = "REFUND_EXCEEDS_DEBIT"
    http_status = 409


class OrderUserMismatchError(OrderError):
    """MA-153 — Wallet holds the order's debit on another user's wallet. A
    data bug, never retried: alarmed and left for support."""

    error_code = "ORDER_USER_MISMATCH"
    http_status = 409


class OrderBusyError(OrderError):
    """MA-143 FR-5 — another worker (the sweep) holds this order's lease.
    Raised on the SQS resume path only; the consumer leaves the message
    unacked, and the redelivery finds the order terminal and no-ops."""

    error_code = "ORDER_BUSY"
    http_status = 409


class CheckoutCancelledError(OrderError):
    """MA-144 PD-1 — the checkout was abandoned before any charge and its
    delivery date passed the cut-off, so it was cancelled without charging.
    Any code the app doesn't know clears its pending key (MA-137), so the
    next Confirm starts afresh."""

    error_code = "CHECKOUT_CANCELLED"
    http_status = 409


class CheckoutNeedsAttentionError(OrderError):
    """MA-144 FR-5 — replay of a checkout the sweep escalated."""

    error_code = "CHECKOUT_NEEDS_ATTENTION"
    http_status = 409


class OrderNotCancellableError(OrderError):
    """MA-154 FR-2 — only a CONFIRMED order can be cancelled by its customer.
    `details`: status."""

    error_code = "ORDER_NOT_CANCELLABLE"
    http_status = 409


class CutoffPassedError(OrderError):
    """MA-154 FR-2 — the cancel deadline (the checkout cut-off, the day
    before delivery) has passed. `details`: cancellableUntil."""

    error_code = "CUTOFF_PASSED"
    http_status = 409


class LeaseLostError(OrderError):
    """MA-144 — this worker's lease on a record expired and someone else
    took it over. Internal: stop without writing anything further."""

    error_code = "LEASE_LOST"
    http_status = 409


# --- MA-37: inventory stock reservation ---


class InventoryUnavailableError(OrderError):
    """Inventory unreachable (after retries) or answering outside its
    contract — transient. A checkout reserving stock fails closed as a
    retryable CHECKOUT_INCOMPLETE; Ops can switch the MA-37 flag off if
    Inventory stays down."""

    error_code = "INVENTORY_UNAVAILABLE"
    http_status = 503


class StockShortError(Exception):
    """Inventory's definite "not enough" for one product (409
    INSUFFICIENT_STOCK, or no stock row at all). Internal to checkout —
    surfaced to the customer as OutOfStockError, listing every short line."""

    def __init__(self, product_id: str, *, requested: int, available: int) -> None:
        super().__init__(f"{product_id}: requested {requested}, available {available}")
        self.product_id = product_id
        self.requested = requested
        self.available = available


class OutOfStockError(OrderError):
    """MA-37: one or more one-time lines can't be reserved. Nothing was
    charged; the cart is untouched. `details.items`:
    [{productId, requested, available}] so the app can point at the lines
    and offer to reduce or remove them."""

    error_code = "OUT_OF_STOCK"
    http_status = 409

"""Typed domain exceptions. Every exception carries a stable `error_code`
and the HTTP status handlers map it to — never a raw traceback."""

from typing import Any


class WalletError(Exception):
    error_code: str = "WALLET_ERROR"
    http_status: int = 500

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class WalletNotFoundError(WalletError):
    error_code = "WALLET_NOT_FOUND"
    http_status = 404


class InvalidCursorError(WalletError):
    error_code = "INVALID_CURSOR"
    http_status = 400


class ServiceUnavailableError(WalletError):
    """DB unreachable — fail closed (never silently return a stale/empty
    balance or ledger)."""

    error_code = "SERVICE_UNAVAILABLE"
    http_status = 503


class RetryableConsumerError(WalletError):
    """Raised by the events consumer when a message cannot be processed
    *now* but must not be dropped (e.g. a recharge PaymentConfirmed
    arrives before the wallet's UserRegistered create was processed). The
    consumer leaves the SQS message in-queue → redelivery → DLQ after the
    redrive count, with an alarm. Never acked-and-dropped."""

    error_code = "CONSUMER_RETRYABLE"
    http_status = 503


class OrderUserMismatchError(WalletError):
    """A replayed `debit_for_order` for an already-debited `orderId`
    resolves to a wallet different from the one just locked. `orderId` is
    server-generated and globally unique, so this should be impossible —
    checked defensively rather than trusting it, the only place this can
    run since it's entirely local data (no Order Service call needed)."""

    error_code = "ORDER_USER_MISMATCH"
    http_status = 400


class DebitNotFoundError(WalletError):
    """MA-142 — no ORDER_DEBIT ledger entry for the order. An expected
    answer (the order was never charged), not an alarm condition."""

    error_code = "DEBIT_NOT_FOUND"
    http_status = 404


class DebitVoidedError(WalletError):
    """MA-142 FR-3 — `POST /wallet/internal/debit` for an order that Order
    Service already voided (closed without charge). Nothing is written.
    Should be rare: it means a late debit raced the close."""

    error_code = "DEBIT_VOIDED"
    http_status = 409


class AlreadyDebitedError(WalletError):
    """MA-142 FR-2 — a void for an order that was already debited. The
    debit is returned under `details` so the caller resumes instead of
    closing. Nothing is written."""

    error_code = "ALREADY_DEBITED"
    http_status = 409


class RefundDebitNotFoundError(DebitNotFoundError):
    """MA-153 FR-4 — a refund for an order with no ORDER_DEBIT (never
    charged, or voided). Same code as MA-142's lookup, but a 409: the
    lookup's 404 means "not debited yet", while here the refund is refused.
    A subclass so the lookup route's status doesn't change."""

    http_status = 409


class RefundOrderUserMismatchError(OrderUserMismatchError):
    """MA-153 FR-4 — the order's debit (or an earlier refund of it) is on a
    different wallet than the caller's. A 409 here; the debit route keeps
    its 400."""

    http_status = 409


class RefundExceedsDebitError(WalletError):
    """MA-153 FR-2 step 4 — this refund plus earlier ones for the order would
    exceed what was debited. `details`: debitedPaise, alreadyRefundedPaise."""

    error_code = "REFUND_EXCEEDS_DEBIT"
    http_status = 409


class InvalidOrderIdError(WalletError):
    error_code = "VALIDATION_ERROR"
    http_status = 400


class InvalidTransactionTypeError(WalletError):
    """MA-148 FR-1 — `GET /wallet/me/transactions?types=` named an unknown,
    empty or malformed ledger type. Nothing is read."""

    error_code = "VALIDATION_ERROR"
    http_status = 400


class InvalidAmountError(WalletError):
    error_code = "INVALID_AMOUNT"
    http_status = 400


class WalletProvisioningPendingError(WalletError):
    """Raised by the synchronous `debit_for_order` path (MA-25/MA-130)
    when no wallet row exists yet for this user — the same
    UserRegistered-before-wallet-exists race `credit_recharge` already
    treats as retryable via `RetryableConsumerError`, but this call comes
    from Order Service over HTTP, not an SQS consumer, so it must surface
    as a retryable HTTP status (503) rather than a queue-level retry.
    Deliberately distinct from `WALLET_NOT_ACTIVE` (a settled,
    non-retryable state, returned as a normal 200 `DebitOutcome` instead)
    — folding the two together would let a subscription's first-ever
    order (created moments after registration) permanently fail instead
    of retrying once provisioning catches up."""

    error_code = "WALLET_PROVISIONING_PENDING"
    http_status = 503


class AdminQueryError(WalletError):
    """A bad filter or page on an admin list."""

    error_code = "VALIDATION_ERROR"
    http_status = 400

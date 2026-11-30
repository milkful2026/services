"""MA-143 reconciliation sweep: finishes or safely closes records a crash or
a dependency outage left half-done.

Subscription orders stuck CREATED (MA-143 FR-4): charged once through the
same debit step `materialize`'s crash-resume uses while before their
charge deadline (23:00 IST the day before delivery by default — not the
20:00 cut-off, which has already passed when the Daily Run creates them);
past it, closed without charge (FR-4a): Wallet voids the order first, so a
lost-response debit can never land on a closed order, and one that already
landed is confirmed instead.

Checkouts abandoned IN_PROGRESS (MA-144): resumed through the same steps
a customer retry runs; cancelled through the same void when nothing was
charged and the delivery date has passed its cut-off (PD-1); completed
with the unstarted subscription lines left in the cart (their keys
carried) when the budget runs out after payment (PD-2); otherwise
escalated.

Escalated orders whose charge is unknown are settled against Wallet each
run (FR-4b), and a charged one is alarmed.

Orders holding an Inventory stock reservation (MA-37) are committed once
their delivery cut-off passes — the order is locked in, so its stock
leaves on_hand. Until then it stays only *reserved*, so a customer cancel
before the cut-off can hand it back (Inventory releases it on the
OrderCancelled event). This pass runs whatever the feature flag says: it
only touches orders that actually reserved stock.

Customer cancels whose refund is still PENDING (MA-154 FR-5) are refunded
through the same step the cancel request runs, once they're a minute old
(so the request's own attempt isn't raced).

Every record is worked under a lease (see the repository), so the sweep,
SQS redelivery and several Order tasks never run the same record at once.
Failed attempts are counted; at the budget the record is escalated
rather than retried for ever.
"""

import logging
from collections import Counter
from datetime import datetime, timedelta

from domain.checkout_models import CheckoutStatus, CheckoutStep
from domain.cutoff import IST, delivery_cutoff_passed
from domain.exceptions import (
    CheckoutCancelledError,
    CheckoutIncompleteError,
    DebitVoidedError,
    InsufficientBalanceError,
    InventoryUnavailableError,
    LeaseLostError,
    OrderError,
    WalletNotActiveError,
    WalletUnavailableError,
)
from domain.models import (
    FAILURE_CUTOFF_PASSED,
    FAILURE_SWEEP_EXHAUSTED,
    ChargeState,
    OrderStatus,
    RefundState,
    StockState,
    Voided,
)

logger = logging.getLogger(__name__)

_ORDER_FLOW = "sweep.subscription_order"
_CHECKOUT_FLOW = "sweep.checkout"
_SETTLE_FLOW = "sweep.settle"
# MA-154 FR-5: leave the cancel request's own refund attempt a minute.
_REFUND_GRACE_SECONDS = 60


class SweepService:
    def __init__(
        self,
        repository,
        order_service,
        metrics,
        *,
        wallet_client,
        owner: str,
        charge_deadline_hour_ist: int,
        subscription_order_stale_seconds: float,
        max_attempts: int,
        lease_seconds: float,
        batch_size: int,
        checkout_service=None,
        checkout_stale_seconds: float = 600,
        inventory_client=None,
        cutoff_hour_ist: int = 20,
    ) -> None:
        self._repo = repository
        self._order_service = order_service
        self._metrics = metrics
        self._wallet = wallet_client
        self._owner = owner
        self._charge_deadline_hour_ist = charge_deadline_hour_ist
        self._order_stale_seconds = subscription_order_stale_seconds
        self._max_attempts = max_attempts
        self._lease_seconds = lease_seconds
        self._batch_size = batch_size
        self._checkout_service = checkout_service
        self._checkout_stale_seconds = checkout_stale_seconds
        self._inventory = inventory_client
        self._cutoff_hour_ist = cutoff_hour_ist

    # --- FR-4: stuck subscription orders ---

    def sweep_subscription_orders(self, correlation_id: str, now: datetime) -> Counter:
        counts: Counter = Counter()
        order_ids = self._repo.list_stale_subscription_orders(
            self._order_stale_seconds, self._batch_size
        )
        for order_id in order_ids:
            counts["found"] += 1
            self._metrics.emit(f"{_ORDER_FLOW}.found")
            try:
                outcome = self._sweep_order(order_id, correlation_id, now)
            except Exception as exc:  # noqa: BLE001 — one record never stops the run
                logger.exception(
                    "sweep.subscription_order: unexpected error",
                    extra={"orderId": order_id, "correlationId": correlation_id},
                )
                outcome = self._record_order_failure(
                    order_id, f"UNEXPECTED:{type(exc).__name__}", correlation_id
                )
            if outcome:
                counts[outcome] += 1
        return counts

    def _sweep_order(self, order_id: str, correlation_id: str, now: datetime) -> str | None:
        if not self._repo.claim_order(order_id, self._owner, self._lease_seconds):
            return None  # another worker has it
        order = self._repo.get(order_id)
        if order is None or order.status != OrderStatus.CREATED:
            self._repo.release_order(order_id, self._owner)
            return None
        attempt = order.sweep_attempts + 1

        try:
            if delivery_cutoff_passed(order.delivery_date, now, self._charge_deadline_hour_ist):
                return self._close_without_charge(order, attempt, correlation_id)
            self._metrics.emit(f"{_ORDER_FLOW}.resumed")
            # Charges once, or replays a debit the crashed attempt already made.
            self._order_service.resume_debit(order, correlation_id)
        except WalletUnavailableError as exc:
            return self._record_order_failure(order.id, exc.error_code, correlation_id)
        except DebitVoidedError:
            # Another worker closed this order (FR-4a); nothing to do here.
            self._repo.release_order(order.id, self._owner)
            self._log(order.id, attempt, "skipped_voided", correlation_id)
            return "skipped"
        except LeaseLostError:
            self._log(order.id, attempt, "lease_lost", correlation_id)
            return "lease_lost"
        return self._order_outcome(order.id, attempt, correlation_id)

    def _close_without_charge(self, order, attempt: int, correlation_id: str) -> str:
        """MA-143 FR-4a — past the charge deadline. Close only once Wallet
        has voided the order; if a lost debit already landed, confirm it
        (its debit replays) and alarm. WalletUnavailableError propagates:
        never close on an unknown answer."""
        self._renew_order_lease(order.id)
        outcome = self._wallet.void_debit(order.user_id, order.id)
        if isinstance(outcome, Voided):
            self._repo.close_order(order.id, self._owner, FAILURE_CUTOFF_PASSED)
            self._log(
                order.id, attempt, "escalated", correlation_id, FAILURE_CUTOFF_PASSED,
                charge_state=ChargeState.NOT_CHARGED,
            )
            self._metrics.emit(f"{_ORDER_FLOW}.escalated", reason=FAILURE_CUTOFF_PASSED)
            return "escalated"
        logger.warning(
            "sweep.subscription_order: charged after the deadline",
            extra={"orderId": order.id, "correlationId": correlation_id},
        )
        self._metrics.emit(f"{_ORDER_FLOW}.charged_after_cutoff")
        self._renew_order_lease(order.id)
        self._order_service.resume_debit(order, correlation_id)
        return self._order_outcome(order.id, attempt, correlation_id)

    def _order_outcome(self, order_id: str, attempt: int, correlation_id: str) -> str:
        after = self._repo.get(order_id)
        outcome = "confirmed" if after.status == OrderStatus.CONFIRMED else "payment_failed"
        self._log(order_id, attempt, outcome, correlation_id)
        self._metrics.emit(f"{_ORDER_FLOW}.{outcome}")
        return outcome

    def _renew_order_lease(self, order_id: str) -> None:
        if not self._repo.renew_order(order_id, self._owner, self._lease_seconds):
            raise LeaseLostError("Lease lost mid-sweep", {"orderId": order_id})

    def _record_order_failure(self, order_id: str, error_code: str, correlation_id: str) -> str:
        self._metrics.emit(f"{_ORDER_FLOW}.failed_attempt", error=error_code)
        try:
            escalated = self._repo.record_order_sweep_failure(
                order_id, self._owner, error_code, self._max_attempts
            )
        except OrderError:
            # DB trouble too — the lease simply expires and a later run retries.
            logger.exception(
                "sweep.subscription_order: could not record the failed attempt",
                extra={"orderId": order_id, "correlationId": correlation_id},
            )
            return "failed_attempt"
        if escalated:
            self._log(order_id, None, "escalated", correlation_id, FAILURE_SWEEP_EXHAUSTED,
                      charge_state=ChargeState.UNKNOWN)
            self._metrics.emit(f"{_ORDER_FLOW}.escalated", reason=FAILURE_SWEEP_EXHAUSTED)
            return "escalated"
        self._log(order_id, None, "failed_attempt", correlation_id, error_code)
        return "failed_attempt"

    # --- FR-4b: charge settle pass ---

    def settle_unknown_charges(self, correlation_id: str, now: datetime) -> Counter:
        """Escalated orders whose charge is UNKNOWN: void them now that
        Wallet may be back. Never changes `status` and never charges; it only
        records what happened, and alarms if the customer was charged."""
        counts: Counter = Counter()
        for order_id in self._repo.list_unknown_charge_orders(self._batch_size):
            counts["found"] += 1
            try:
                outcome = self._settle(order_id, correlation_id)
            except Exception:  # noqa: BLE001 — one record never stops the run
                logger.exception(
                    "sweep.settle: unexpected error",
                    extra={"orderId": order_id, "correlationId": correlation_id},
                )
                self._release_quietly(order_id)
                outcome = "failed"
            if outcome:
                counts[outcome] += 1
        return counts

    def _settle(self, order_id: str, correlation_id: str) -> str | None:
        if not self._repo.claim_unknown_charge_order(order_id, self._owner, self._lease_seconds):
            return None
        order = self._repo.get(order_id)
        try:
            outcome = self._wallet.void_debit(order.user_id, order.id)
        except WalletUnavailableError:
            # No budget: already escalated and alarmed; retried next run.
            self._repo.release_order(order_id, self._owner)
            return "unavailable"
        if isinstance(outcome, Voided):
            self._repo.settle_charge_state(order_id, self._owner, ChargeState.NOT_CHARGED)
            self._metrics.emit(f"{_SETTLE_FLOW}.settled_not_charged")
            self._log(order_id, None, "settled_not_charged", correlation_id,
                      charge_state=ChargeState.NOT_CHARGED)
            return "settled_not_charged"
        self._repo.settle_charge_state(order_id, self._owner, ChargeState.CHARGED)
        self._metrics.emit(f"{_SETTLE_FLOW}.escalated_charged")
        # Alarm: paid for an order that isn't confirmed — ops deliver or refund.
        logger.error(
            "sweep.settle: escalated order was charged",
            extra={
                "orderId": order.id,
                "userId": order.user_id,
                "amountPaise": outcome.amount_paise,
                "debitedAt": outcome.debited_at.isoformat(),
                "chargeState": ChargeState.CHARGED.value,
                "correlationId": correlation_id,
                "claimOwner": self._owner,
            },
        )
        return "escalated_charged"

    # --- MA-37: commit reserved stock at the delivery cut-off ---

    def commit_reserved_stock(self, correlation_id: str, now: datetime) -> Counter:
        counts: Counter = Counter()
        if self._inventory is None:
            return counts
        for order_id in self._repo.list_orders_to_commit_stock(
            self._latest_locked_delivery_date(now), self._batch_size
        ):
            counts["found"] += 1
            try:
                outcome = self._commit_order_stock(order_id, correlation_id)
            except Exception:  # noqa: BLE001 — one record never stops the run
                logger.exception(
                    "sweep.stock_commit: unexpected error",
                    extra={"orderId": order_id, "correlationId": correlation_id},
                )
                outcome = "error"
            counts[outcome] += 1
        return counts

    def _latest_locked_delivery_date(self, now: datetime):
        """The latest delivery date whose cut-off (`cutoff_hour_ist`:00 IST
        the day before) has passed: tomorrow once today's cut-off is past,
        else today."""
        local = now.astimezone(IST)
        today = local.date()
        return today + timedelta(days=1) if local.hour >= self._cutoff_hour_ist else today

    def _commit_order_stock(self, order_id: str, correlation_id: str) -> str:
        """Commit each product's reservation (idempotent in Inventory), then
        record COMMITTED. A reservation Inventory no longer holds (e.g. its
        TTL ran out during a long sweep outage) is logged, not retried for
        ever — the order is locked in either way."""
        order = self._repo.get(order_id)
        if order is None or order.stock_state != StockState.RESERVED:
            return "skipped"
        totals: dict[str, int] = {}
        for item in order.item_list():
            totals[item.product_id] = totals.get(item.product_id, 0) + item.quantity
        missing = []
        try:
            for product_id in totals:
                status = self._inventory.commit(product_id, order.id, correlation_id)
                if status != StockState.COMMITTED.value:
                    missing.append({"productId": product_id, "status": status})
        except InventoryUnavailableError:
            return "inventory_unavailable"  # next run retries
        if missing:
            logger.error(
                "sweep.stock_commit: reservation not held at cut-off",
                extra={"orderId": order.id, "products": missing, "correlationId": correlation_id},
            )
            self._metrics.emit("order.stock.commit_missing", value=len(missing))
        self._repo.set_stock_state(order.id, StockState.COMMITTED)
        return "committed"

    # --- MA-154 FR-5: refunds still PENDING ---

    def finish_pending_refunds(self, correlation_id: str, now: datetime) -> Counter:
        counts: Counter = Counter()
        for order_id in self._repo.list_pending_refunds(_REFUND_GRACE_SECONDS, self._batch_size):
            counts["found"] += 1
            try:
                outcome = self._finish_refund(order_id, correlation_id)
            except Exception:  # noqa: BLE001 — one record never stops the run
                logger.exception(
                    "sweep.refund: unexpected error",
                    extra={"orderId": order_id, "correlationId": correlation_id},
                )
                self._release_quietly(order_id)
                outcome = "error"
            if outcome:
                counts[outcome] += 1
        oldest = self._repo.oldest_pending_refund_at()
        age = max(0, int((now - oldest).total_seconds())) if oldest else 0
        # Alarm when > 15 min (MA-154 FR-5).
        self._metrics.emit("order.refund.pending_age_seconds", value=age)
        return counts

    def _finish_refund(self, order_id: str, correlation_id: str) -> str | None:
        if not self._repo.claim_pending_refund(order_id, self._owner, self._lease_seconds):
            return None  # another worker has it
        order = self._repo.get(order_id)
        if order is None or order.refund_state != RefundState.PENDING:
            self._repo.release_order(order_id, self._owner)
            return None
        return self._order_service.finish_refund(order, correlation_id, owner=self._owner)

    def _release_quietly(self, order_id: str) -> None:
        try:
            self._repo.release_order(order_id, self._owner)
        except OrderError:
            pass  # the lease expires on its own

    # --- MA-144: abandoned checkouts ---

    def sweep_checkouts(self, correlation_id: str, now: datetime) -> Counter:
        counts: Counter = Counter()
        if self._checkout_service is None:
            return counts
        checkout_ids = self._repo.list_stale_checkouts(
            self._checkout_stale_seconds, self._batch_size
        )
        for checkout_id in checkout_ids:
            counts["found"] += 1
            self._metrics.emit(f"{_CHECKOUT_FLOW}.found")
            try:
                outcome = self._sweep_checkout(checkout_id, correlation_id, now)
            except Exception as exc:  # noqa: BLE001 — one record never stops the run
                logger.exception(
                    "sweep.checkout: unexpected error",
                    extra={"checkoutId": checkout_id, "correlationId": correlation_id},
                )
                outcome = self._record_checkout_failure(
                    checkout_id, f"UNEXPECTED:{type(exc).__name__}", correlation_id
                )
            if outcome:
                counts[outcome] += 1
        return counts

    def _sweep_checkout(self, checkout_id: str, correlation_id: str, now: datetime) -> str | None:
        if not self._repo.claim_checkout(checkout_id, self._owner, self._lease_seconds):
            return None  # another worker has it
        checkout = self._repo.get_checkout_by_id(checkout_id)
        if checkout is None or checkout.status != CheckoutStatus.IN_PROGRESS:
            self._repo.release_checkout(checkout_id, self._owner)
            return None
        checkout.claim_owner = self._owner
        try:
            pd1 = self._checkout_service.cancel_if_cutoff_passed(checkout, now)
            if pd1 == "cancelled":
                return self._checkout_outcome(checkout_id, "cancelled", correlation_id)
            if pd1 == "charged":
                self._metrics.emit(f"{_CHECKOUT_FLOW}.charged_after_cutoff")
            self._metrics.emit(f"{_CHECKOUT_FLOW}.resumed")
            self._checkout_service.resume(checkout, correlation_id)
        except (InsufficientBalanceError, WalletNotActiveError):
            return self._checkout_outcome(checkout_id, "payment_failed", correlation_id)
        except CheckoutCancelledError:
            # FR-3: our debit was refused DEBIT_VOIDED; the cancel is finished.
            return self._checkout_outcome(checkout_id, "cancelled", correlation_id)
        except LeaseLostError:
            logger.warning(
                "sweep.checkout: lease lost mid-run, stopping",
                extra={"checkoutId": checkout_id, "correlationId": correlation_id},
            )
            return "lease_lost"
        except (CheckoutIncompleteError, WalletUnavailableError) as exc:
            cause = exc.__cause__ if isinstance(exc, CheckoutIncompleteError) else exc
            code = getattr(cause, "error_code", None) or exc.error_code
            return self._record_checkout_failure(checkout_id, code, correlation_id)
        return self._checkout_outcome(checkout_id, "completed", correlation_id)

    def _record_checkout_failure(
        self, checkout_id: str, error_code: str, correlation_id: str
    ) -> str:
        self._metrics.emit(f"{_CHECKOUT_FLOW}.failed_attempt", error=error_code)
        try:
            attempts = self._repo.record_checkout_sweep_failure(
                checkout_id, self._owner, error_code
            )
            if attempts < self._max_attempts:
                self._repo.release_checkout(checkout_id, self._owner)
                self._log_checkout(checkout_id, attempts, "failed_attempt", correlation_id)
                return "failed_attempt"
            return self._exhausted(checkout_id, correlation_id)
        except OrderError:
            # DB trouble too — the lease simply expires and a later run retries.
            logger.exception(
                "sweep.checkout: could not record the failed attempt",
                extra={"checkoutId": checkout_id, "correlationId": correlation_id},
            )
            return "failed_attempt"

    def _exhausted(self, checkout_id: str, correlation_id: str) -> str:
        """MA-144 FR-4 — the budget is spent; what's safe depends on how far
        the checkout got."""
        checkout = self._repo.get_checkout_by_id(checkout_id)
        checkout.claim_owner = self._owner
        if checkout.step == CheckoutStep.PAID:
            # PD-2: paid, subscriptions keep failing — complete with those
            # lines left in the cart rather than holding the order hostage.
            try:
                self._checkout_service.finish_partial(checkout, correlation_id)
            except CheckoutIncompleteError:
                return self._escalate_checkout(checkout_id, "CART_CLEAR_FAILED", None,
                                               correlation_id)
            self._metrics.emit(f"{_CHECKOUT_FLOW}.completed_partial")
            self._metrics.emit(f"{_CHECKOUT_FLOW}.escalated", reason="SUBSCRIPTIONS_ABANDONED")
            self._log_checkout(checkout_id, None, "completed_partial", correlation_id)
            return "completed_partial"
        if checkout.step == CheckoutStep.STARTED:
            # Couldn't find out whether the customer was charged.
            return self._escalate_checkout(
                checkout_id, "CHARGE_UNKNOWN", checkout.order_id, correlation_id
            )
        return self._escalate_checkout(checkout_id, "CART_CLEAR_FAILED", None, correlation_id)

    def _escalate_checkout(
        self, checkout_id: str, reason: str, order_id: str | None, correlation_id: str
    ) -> str:
        self._repo.escalate_checkout(checkout_id, self._owner, reason, order_id)
        self._metrics.emit(f"{_CHECKOUT_FLOW}.escalated", reason=reason)
        self._log_checkout(checkout_id, None, "escalated", correlation_id, reason)
        return "escalated"

    def _checkout_outcome(self, checkout_id: str, outcome: str, correlation_id: str) -> str:
        self._metrics.emit(f"{_CHECKOUT_FLOW}.{outcome}")
        self._log_checkout(checkout_id, None, outcome, correlation_id)
        return outcome

    def _log_checkout(
        self,
        checkout_id: str,
        attempt: int | None,
        outcome: str,
        correlation_id: str,
        reason: str | None = None,
    ) -> None:
        logger.info(
            "sweep.checkout",
            extra={
                "checkoutId": checkout_id,
                "attempt": attempt,
                "outcome": outcome,
                "reason": reason,
                "correlationId": correlation_id,
                "claimOwner": self._owner,
            },
        )

    def _log(
        self,
        order_id: str,
        attempt: int | None,
        outcome: str,
        correlation_id: str,
        reason: str | None = None,
        *,
        charge_state: ChargeState | None = None,
    ) -> None:
        extra = {
            "orderId": order_id,
            "attempt": attempt,
            "outcome": outcome,
            "reason": reason,
            "correlationId": correlation_id,
            "claimOwner": self._owner,
        }
        if charge_state is not None:
            extra["chargeState"] = charge_state.value
        logger.info("sweep.subscription_order", extra=extra)

"""`InventoryStockService` — MA-118 (reserve/commit/release, batch &
expiry, read API), MA-119 (admin manual adjustment & audit trail), and
MA-150 (admin receive, batch detail, stock list, audit-log read). One
service, extended by each spec in turn, per the impl-plan's own framing
("new domain method ... alongside MA-118's reserve/commit/release and
MA-119's adjust" — MA-150 §6).

Event publication (FR-6) is a direct, synchronous `StockEventPublisherPort`
call made *after* the repository's write transaction has already
committed — not a table-backed transactional outbox like
wallet/user/cart/payment use. This is a deliberate, documented departure
from those services' pattern, not an oversight: the impl-plan (§4) notes
Inventory has no outbound synchronous call to compensate for, and FR-6's
own consumer (Catalog) already tolerates at-least-once/best-effort
delivery (it dedupes on `eventId`, per FR-6's payload contract) — adding
an outbox table and a separate polling publisher would duplicate
mechanism for a guarantee this spec doesn't actually need. A publish
failure here is logged by the adapter and swallowed (see
adapters/stock_event_publisher.py) rather than rolling back or retrying
the already-committed DB write, consistent with NFR Reliability's own
framing (the write and the audit row must be atomic with each other; the
event is a secondary effect of an already-true fact, not a commit
gate).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime

from adapters.interfaces import StockEventPublisherPort, StockRepositoryPort
from domain.exceptions import ValidationError
from domain.models import (
    AuditLogEntry,
    OfflineMovementResult,
    OfflineReversalResult,
    Page,
    Reservation,
    Stock,
    StockBatch,
    StockState,
    StockSummary,
)

logger = logging.getLogger(__name__)

_DEFAULT_TTL_SECONDS = 900  # 15 min, MA-118 §12 Q1's assumed default

# MA-164 §6 request rules.
_ORDER_REF = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_OFFLINE_KINDS = ("SALE", "EDIT", "CANCEL")
_MAX_OFFLINE_LINES = 50


class InventoryStockService:
    def __init__(
        self,
        repository: StockRepositoryPort,
        event_publisher: StockEventPublisherPort,
        default_ttl_seconds: int = _DEFAULT_TTL_SECONDS,
    ) -> None:
        self._repository = repository
        self._event_publisher = event_publisher
        self._default_ttl_seconds = default_ttl_seconds

    # --- FR-1 ------------------------------------------------------------

    def get_summary(self, product_id: str) -> StockSummary:
        return self._load_summary(product_id)

    # --- FR-2/FR-3/FR-4: reserve/commit/release --------------------------

    def reserve(
        self,
        product_id: str,
        order_ref: str,
        quantity: int,
        ttl_seconds: int | None = None,
    ) -> Reservation:
        if quantity <= 0:
            raise ValidationError("quantity must be a positive integer")
        reservation, created = self._repository.reserve(
            product_id, order_ref, quantity, ttl_seconds or self._default_ttl_seconds
        )
        # Always publish — including the created=False idempotent-replay
        # case — so a retry after a failed first-call publish (logged and
        # swallowed below, never raised; see module docstring) gets a
        # second chance to reach Catalog. Every other mutator here
        # (commit/release/handle_order_cancelled/run_ttl_sweep) already
        # republishes unconditionally on its own no-op case; reserve() was
        # previously the one path where a dropped event could never
        # self-heal, since a retry with the same idempotency key always
        # returns created=False. available_delta is 0 on replay, not
        # -quantity again: the LowStock threshold-crossing check below
        # derives "available before this call" from this delta, and a
        # replay's true delta since the real (first) creation is 0 — using
        # -quantity here would fabricate a crossing that either already
        # fired on the original call or never happened, triggering a
        # spurious duplicate LowStock event on every retry.
        self._publish_after_change(product_id, available_delta=-quantity if created else 0)
        return reservation

    def commit(self, product_id: str, order_ref: str) -> Reservation:
        # commit() only mutates on_hand when it actually transitions
        # RESERVED -> COMMITTED; the repository reports this directly as
        # `changed`, observed under the same lock that performs the write
        # — not inferred here via a separate unlocked before/after
        # on_hand read. That previous approach raced a concurrent
        # adjust()/receive_stock() on the same product landing between
        # the unlocked read and the locked commit, which could corrupt
        # the diff (masking a real transition, or firing a spurious
        # publish for someone else's change). commit() never changes
        # `available` (on_hand and reserved both move by the same
        # amount, per stock_repository.py's module docstring), so there
        # is never a LowStock crossing to check here.
        reservation, changed = self._repository.commit_reservation(product_id, order_ref)
        if changed:
            loaded = self._repository.get_stock_with_next_batch(product_id)
            if loaded is not None:
                self._event_publisher.publish_stock_changed(_summarize(*loaded))
        return reservation

    def release(self, product_id: str, order_ref: str) -> Reservation:
        reservation = self._repository.release_reservation(product_id, order_ref)
        if reservation.status.value == "RELEASED":
            # Same idempotency ambiguity as commit() above: the
            # repository returns the same object whether this call
            # actually transitioned the row or found it already
            # terminal. A second `available` read would be needed to
            # tell those apart precisely; since a no-op release leaves
            # `available` unchanged, publishing StockChanged redundantly
            # on a no-op is harmless (Catalog dedupes on `eventId`, FR-6)
            # — simpler than threading a `changed` flag through the port
            # for a case whose only cost is one extra, idempotent publish.
            self._publish_after_change(product_id, available_delta=0)
        return reservation

    def handle_order_cancelled(self, order_ref: str) -> list[Reservation]:
        released = self._repository.release_by_order_ref(order_ref)
        for reservation in released:
            self._publish_after_change(reservation.product_id, available_delta=0)
        return released

    def run_ttl_sweep(self, limit: int = 100) -> list[Reservation]:
        released = self._repository.sweep_expired_reservations(limit)
        for reservation in released:
            self._publish_after_change(reservation.product_id, available_delta=0)
        return released

    # --- MA-119 FR-1: admin adjustment ------------------------------------

    def adjust(
        self, product_id: str, admin_id: str, adjustment: int, reason: str | None
    ) -> tuple[Stock, AuditLogEntry]:
        if adjustment == 0:
            raise ValidationError("adjustment must be a non-zero integer")
        stock, audit_entry = self._repository.adjust(product_id, admin_id, adjustment, reason)
        self._publish_after_change(product_id, available_delta=adjustment)
        return stock, audit_entry

    # --- Selling switch ----------------------------------------------------

    def set_selling_enabled(
        self, product_id: str, enabled: bool, admin_id: str, reason: str | None
    ) -> tuple[StockSummary, AuditLogEntry | None]:
        """Turns selling on/off for one product. Off makes it behave exactly
        like zero stock (OUT_OF_STOCK, reservations refused) while keeping
        on_hand/reserved as they are. Publishes StockChanged so Catalog and
        the mobile app update. A no-op change (already in that state)
        writes no audit row. LowStock is deliberately not raised: switching
        selling off isn't stock running low."""
        stock, audit_entry = self._repository.set_selling_enabled(product_id, enabled, admin_id, reason)
        if audit_entry is not None:
            self._publish_after_change(product_id, available_delta=0)
        return self._load_summary(product_id), audit_entry

    # --- MA-150 FR-1: receive ---------------------------------------------

    def receive(
        self,
        product_id: str,
        quantity: int,
        expiry_date: date,
        admin_id: str,
        reason: str | None,
        available_from: date | None = None,
    ) -> tuple[StockBatch, Stock, AuditLogEntry]:
        if quantity <= 0:
            raise ValidationError("quantity must be a positive integer")
        if expiry_date < datetime.now(UTC).date():
            raise ValidationError("expiryDate must not be in the past")
        if available_from is not None and available_from < datetime.now(UTC).date():
            raise ValidationError("availableFrom must not be in the past")
        batch, stock, audit_entry = self._repository.receive_stock(
            product_id, quantity, expiry_date, admin_id, reason, available_from
        )
        self._publish_after_change(product_id, available_delta=quantity)
        return batch, stock, audit_entry

    # --- MA-164: offline sale stock movements ----------------------------

    def apply_offline_movement(
        self, order_ref: str, revision, kind, actor_admin_id, lines
    ) -> OfflineMovementResult:
        """Validates the request (MA-164 §6), applies it all-or-nothing,
        then publishes StockChanged per product (FR-6)."""
        parsed = _validate_offline_request(order_ref, revision, kind, actor_admin_id, lines)
        request_hash = _offline_request_hash(kind, parsed)
        result = self._repository.apply_offline_movement(
            order_ref, revision, kind, actor_admin_id, parsed, request_hash
        )
        logger.info(
            "offline_movement order_ref=%s revision=%s kind=%s lines=%s outcome=%s",
            order_ref, revision, kind, len(parsed), "replayed" if result.replayed else "applied",
        )
        for line in result.lines:
            delta = 0 if result.replayed else line.delta
            self._publish_after_change(line.product_id, available_delta=delta, offline=True)
        return result

    def reverse_offline_movement(
        self, order_ref: str, revision, actor_admin_id
    ) -> OfflineReversalResult:
        if not isinstance(order_ref, str) or not _ORDER_REF.match(order_ref):
            raise ValidationError("orderRef must be 1-64 letters, digits, - or _")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise ValidationError("revision must be an integer of at least 1")
        if not isinstance(actor_admin_id, str) or not 1 <= len(actor_admin_id) <= 64:
            raise ValidationError("actorAdminId is required (at most 64 characters)")
        result = self._repository.reverse_offline_movement(order_ref, revision, actor_admin_id)
        logger.info(
            "offline_movement_reversal order_ref=%s revision=%s reversed=%s clamped=%s",
            order_ref, revision, result.reversed, len(result.clamped),
        )
        for product_id in result.product_ids:
            # Direction varies per product and a reversal never lowers stock
            # below what the original state was, so no LowStock check.
            self._publish_after_change(product_id, available_delta=0)
        return result

    # --- MA-150 FR-2/FR-3/FR-4: admin reads -------------------------------

    def get_batches(self, product_id: str) -> list[StockBatch]:
        return self._repository.get_batches(product_id)

    def list_stock(
        self, status_filter: StockState | None, page: int, page_size: int
    ) -> Page:
        return self._repository.list_stock(status_filter, page, page_size)

    def get_audit_log(self, product_id: str, page: int, page_size: int) -> Page:
        return self._repository.get_audit_log(product_id, page, page_size)

    # --- FR-8 --------------------------------------------------------------

    def provision_product(self, product_id: str) -> bool:
        return self._repository.provision_stock_if_absent(product_id)

    # --- internal ------------------------------------------------------

    def _load_summary(self, product_id: str) -> StockSummary:
        from domain.exceptions import ProductNotFoundError

        loaded = self._repository.get_stock_with_next_batch(product_id)
        if loaded is None:
            raise ProductNotFoundError(f"Unknown product {product_id!r}")
        stock, next_batch = loaded
        return _summarize(stock, next_batch)

    def _publish_after_change(
        self, product_id: str, available_delta: int, offline: bool = False
    ) -> None:
        """Publishes StockChanged (always) and LowStock (only on a
        downward crossing of `low_stock_threshold`) for the product's
        *current* state, computing the pre-change `available` via simple
        arithmetic from the known delta rather than an extra locked read
        — see module docstring. `available_delta=0` is used by the
        idempotent-no-op/already-terminal paths above, where it's cheaper
        to publish a redundant (but harmless, per FR-6's `eventId`-dedupe
        contract) StockChanged than to thread a `changed` boolean through
        every repository method."""
        loaded = self._repository.get_stock_with_next_batch(product_id)
        if loaded is None:
            return
        stock, next_batch = loaded
        summary = _summarize(stock, next_batch)
        self._event_publisher.publish_stock_changed(summary)

        if offline and not stock.selling_enabled:
            # MA-164 FR-6 / D12: the published `available` stays 0 while
            # selling is off, so an offline sale must not look like a drop.
            available_delta = 0

        previous_available = summary.available - available_delta
        if (
            available_delta < 0
            and previous_available >= stock.low_stock_threshold
            and summary.available < stock.low_stock_threshold
        ):
            self._event_publisher.publish_low_stock(summary)


def _summarize(stock: Stock, next_batch) -> StockSummary:
    if not stock.selling_enabled:
        # Switched off: plain out of stock, never "available from <date>".
        state = StockState.OUT_OF_STOCK
        available_from = None
    elif stock.available > 0:
        state = StockState.IN_STOCK
        available_from = None
    elif next_batch is not None:
        state = StockState.AVAILABLE_FROM
        available_from = next_batch.available_from
    else:
        state = StockState.OUT_OF_STOCK
        available_from = None
    return StockSummary(
        product_id=stock.product_id,
        on_hand=stock.on_hand,
        reserved=stock.reserved,
        available=stock.available,
        low_stock_threshold=stock.low_stock_threshold,
        stock_state=state,
        available_from=available_from,
        selling_enabled=stock.selling_enabled,
    )


def _validate_offline_request(order_ref, revision, kind, actor_admin_id, lines) -> list[tuple[str, int]]:
    def invalid(message: str, reason: str) -> ValidationError:
        return ValidationError(message, {"reason": reason})

    if not isinstance(order_ref, str) or not _ORDER_REF.match(order_ref):
        raise invalid("orderRef must be 1-64 letters, digits, - or _", "INVALID_ORDER_REF")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise invalid("revision must be an integer of at least 1", "INVALID_REVISION")
    if kind not in _OFFLINE_KINDS:
        raise invalid("kind must be SALE, EDIT or CANCEL", "INVALID_KIND")
    if (kind == "SALE") != (revision == 1):
        raise invalid("Revision 1 is always SALE, and SALE is always revision 1",
                      "KIND_REVISION_MISMATCH")
    if not isinstance(actor_admin_id, str) or not 1 <= len(actor_admin_id) <= 64:
        raise invalid("actorAdminId is required (at most 64 characters)", "INVALID_ACTOR")
    if not isinstance(lines, list) or not lines:
        raise invalid("lines must have at least one line", "NO_LINES")
    if len(lines) > _MAX_OFFLINE_LINES:
        raise invalid(f"At most {_MAX_OFFLINE_LINES} lines", "TOO_MANY_LINES")
    parsed: list[tuple[str, int]] = []
    seen: set[str] = set()
    for line in lines:
        if not isinstance(line, dict):
            raise invalid("Each line needs productId and delta", "INVALID_LINE")
        product_id, delta = line.get("productId"), line.get("delta")
        if not isinstance(product_id, str) or not 1 <= len(product_id) <= 64:
            raise invalid("Each line needs a productId", "INVALID_LINE")
        if not isinstance(delta, int) or isinstance(delta, bool):
            raise invalid("delta must be a whole number", "INVALID_LINE")
        if delta == 0:
            raise invalid(f"delta for {product_id!r} can't be 0", "ZERO_DELTA")
        if product_id in seen:
            raise invalid(f"{product_id!r} appears more than once", "DUPLICATE_PRODUCT")
        seen.add(product_id)
        parsed.append((product_id, delta))
    return parsed


def _offline_request_hash(kind: str, lines: list[tuple[str, int]]) -> str:
    canonical = json.dumps(
        {"kind": kind, "lines": sorted([pid, delta] for pid, delta in lines)},
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

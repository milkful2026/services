"""MA-163: offline sales to B2B customers, recorded by an admin.

An offline sale is an order with source OFFLINE, stored CONFIRMED. Stock
moves through Inventory (MA-164) before the order commits; if the commit then
fails, the movement is undone (compensation). It never touches a wallet, is
never swept, writes no event and is never shown to the customer (D9).

Who may do what (D6, D7, D14): any admin with the Orders page records a sale
and marks a Credit sale paid; editing, cancelling and undoing a mark-paid are
SuperAdmin corrections (enforced by the routes, see admin_order_handlers).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from adapters.logging_metrics import LoggingMetricsRecorder
from adapters.order_repository import OfflineUpdate
from domain.cutoff import IST
from domain.exceptions import (
    AlreadyPaidError,
    InsufficientStockError,
    NotSettledCreditError,
    OrderCancelledError,
    OrderNotFoundError,
    RevisionConflictError,
    ValidationError,
)
from domain.models import (
    FAILURE_ADMIN_CANCELLED,
    REFERENCE_REQUIRED_METHODS,
    OfflineSaleChange,
    Order,
    OrderItem,
    OrderSource,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    RefundState,
)

logger = logging.getLogger(__name__)

# Order ids are uuid5(admin id, Idempotency-Key) in this namespace (FR-2), so a
# retried request reuses the same Inventory orderRef and is a replay there.
_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "milkful:order:offline-sale")

MAX_LINES = 50
MAX_QUANTITY = 100_000
MAX_UNIT_PRICE_PAISE = 100_000_000
_REFERENCE = re.compile(r"^[\x20-\x7E]{1,64}$")  # printable ASCII
_KEY_LENGTH = (8, 128)
_REASON_LENGTH = (3, 500)

_ELIGIBLE_ACCOUNT_TYPE = "B2B"
_ACTIVE = "Active"  # User's customer status and Identity-auth's admin status


@dataclass(frozen=True)
class SaleLine:
    product_id: str
    quantity: int
    unit_price_paise: int


@dataclass(frozen=True)
class SaleFields:
    """The editable state of a sale, parsed and checked for shape."""

    sold_by_admin_id: str
    sale_date: date
    payment_method: PaymentMethod
    payment_reference: str | None
    lines: tuple[SaleLine, ...]

    @property
    def amount_paise(self) -> int:
        return sum(line.quantity * line.unit_price_paise for line in self.lines)

    def items(self) -> list[OrderItem]:
        return [OrderItem(l.product_id, l.quantity, l.unit_price_paise) for l in self.lines]


def offline_order_id(admin_id: str, idempotency_key: str) -> str:
    return f"ord_{uuid.uuid5(_ID_NAMESPACE, f'{admin_id}:{idempotency_key}').hex}"


class OfflineSaleService:
    def __init__(
        self,
        repository,
        user_client,
        identity_client,
        catalog_client,
        inventory_client,
        detail: Callable[[str], dict],
        metrics=None,
    ) -> None:
        self._repo = repository
        self._users = user_client
        self._identity = identity_client
        self._catalog = catalog_client
        self._inventory = inventory_client
        # The admin order detail (OrderService.admin_get), offline object included.
        self._detail = detail
        self._metrics = metrics or LoggingMetricsRecorder()

    # --- FR-1, FR-2: record ---

    def record(
        self, admin_id: str, idempotency_key: object, body: dict, now: datetime
    ) -> tuple[dict, bool]:
        """Returns (order detail, created). created is False for a replay of
        the same Idempotency-Key by the same admin, whatever its body."""
        key = _idempotency_key(idempotency_key)
        order_id = offline_order_id(admin_id, key)
        if self._repo.get(order_id) is not None:
            return self._detail(order_id), False

        customer_sub = _customer_sub(body.get("customerSub"))
        fields = parse_sale_fields(body, now)
        self._check_references(
            customer_sub=customer_sub,
            sold_by=fields.sold_by_admin_id,
            new_products=[line.product_id for line in fields.lines],
        )

        order = Order(
            id=order_id,
            user_id=customer_sub,
            subscription_id=None,
            product_id=None,
            quantity=None,
            amount_paise=fields.amount_paise,
            delivery_date=fields.sale_date,
            status=OrderStatus.CONFIRMED,
            confirmed_at=now.astimezone(UTC),
            source=OrderSource.OFFLINE,
            items=fields.items(),
            sold_by_admin_id=fields.sold_by_admin_id,
            entered_by_admin_id=admin_id,
            payment_method=fields.payment_method,
            payment_reference=fields.payment_reference,
            revision=1,
            payment_status=_initial_payment_status(fields.payment_method),
        )
        moves = [(line.product_id, -line.quantity) for line in fields.lines]
        with self._compensating(order_id, 1, admin_id) as stock:
            _, created = self._repo.record_offline(
                order, lambda: stock.apply("SALE", moves)
            )
        if created:
            self._metrics.emit("OfflineSaleRecorded", orderId=order_id)
            logger.info(
                "offline_sale.recorded",
                extra={"orderId": order_id, "adminId": admin_id, "lines": len(fields.lines)},
            )
        return self._detail(order_id), created

    # --- FR-3: edit (SuperAdmin) ---

    def edit(self, order_id: str, admin_id: str, body: dict, now: datetime) -> dict:
        expected = _expected_revision(body.get("expectedRevision"))
        reason = _reason(body.get("reason"))
        fields = parse_sale_fields(body, now)

        # Checks against other services run before the row is locked; the
        # revision check under the lock guarantees they saw the same state.
        current = self._offline_or_404(order_id)
        _check_open(current, expected)
        stored_products = {item.product_id for item in current.items}
        self._check_references(
            customer_sub=None,
            sold_by=(
                fields.sold_by_admin_id
                if fields.sold_by_admin_id != current.sold_by_admin_id
                else None
            ),
            new_products=[l.product_id for l in fields.lines if l.product_id not in stored_products],
        )

        def change(order: Order, stock: _Stock) -> OfflineUpdate:
            _require_offline(order, order_id)
            _check_open(order, expected)
            before = _snapshot(order)
            if _sale_state(order) == _fields_state(fields):
                raise ValidationError(
                    "Nothing has changed", {"reason": "NO_CHANGES"}
                )
            moves = _deltas(order.items, fields.lines)
            if moves:
                stock.apply("EDIT", moves)
            values = {
                "sold_by_admin_id": fields.sold_by_admin_id,
                "delivery_date": fields.sale_date,
                "payment_method": fields.payment_method.value,
                "payment_reference": fields.payment_reference,
                "revision": order.revision + 1,
            }
            if fields.payment_method != order.payment_method:
                # FR-3.4: a new method resets the payment status to match it.
                values.update(_CLEARED_SETTLEMENT)
                values["payment_status"] = _initial_payment_status(fields.payment_method).value
            after_order = _with(order, values, fields.items())
            return OfflineUpdate(
                values=values,
                items=fields.items(),
                change=_change(order, "EDIT", admin_id, reason, before, _snapshot(after_order), now),
            )

        self._update(order_id, admin_id, change)
        self._metrics.emit("OfflineSaleEdited", orderId=order_id)
        return self._detail(order_id)

    # --- FR-4: cancel (SuperAdmin) ---

    def cancel(self, order_id: str, admin_id: str, body: dict, now: datetime) -> dict:
        expected = _expected_revision(body.get("expectedRevision"))
        reason = _reason(body.get("reason"))

        def change(order: Order, stock: _Stock) -> OfflineUpdate:
            _require_offline(order, order_id)
            _check_open(order, expected)
            stock.apply("CANCEL", [(item.product_id, item.quantity) for item in order.items])
            values = {
                "status": OrderStatus.CANCELLED.value,
                "failure_reason": FAILURE_ADMIN_CANCELLED,
                "cancelled_at": now.astimezone(UTC),
                "cancelled_by_admin_id": admin_id,
                "admin_cancel_note": reason,
                "refund_state": RefundState.NOT_REQUIRED.value,
                "revision": order.revision + 1,
            }
            before = _snapshot(order)
            after = {**before, "status": OrderStatus.CANCELLED.value}
            return OfflineUpdate(
                values=values,
                items=None,
                change=_change(order, "CANCEL", admin_id, reason, before, after, now),
            )

        self._update(order_id, admin_id, change)
        self._metrics.emit("OfflineSaleCancelled", orderId=order_id)
        return self._detail(order_id)

    # --- FR-8: mark a Credit sale paid (any Orders-page admin) ---

    def mark_paid(self, order_id: str, admin_id: str, body: dict, now: datetime) -> dict:
        expected = _expected_revision(body.get("expectedRevision"))
        received_via = _method(body.get("receivedVia"), "receivedVia", allow_credit=False)
        reference = _reference(body.get("paymentReference"), received_via)
        paid_on = _date(body.get("paidOn"), "paidOn")
        today = now.astimezone(IST).date()

        def change(order: Order, stock: _Stock) -> OfflineUpdate:
            _require_offline(order, order_id)
            if order.status == OrderStatus.CANCELLED:
                raise OrderCancelledError("This sale has been cancelled")
            if order.payment_status != PaymentStatus.UNPAID:
                raise AlreadyPaidError("This sale is already paid")
            _check_revision(order, expected)
            if not order.delivery_date <= paid_on <= today:
                raise ValidationError(
                    "The payment date must be between the sale date and today",
                    {"reason": "PAID_ON_OUT_OF_RANGE", "fields": {"paidOn": "out of range"}},
                )
            values = {
                "payment_status": PaymentStatus.PAID.value,
                "settled_via": received_via.value,
                "settled_reference": reference,
                "settled_on": paid_on,
                "settled_by_admin_id": admin_id,
                "settled_at": now.astimezone(UTC),
                "revision": order.revision + 1,
            }
            return OfflineUpdate(
                values=values,
                items=None,
                change=_change(
                    order, "PAID", admin_id, "Marked as paid",
                    _payment_snapshot(order), _payment_snapshot(_with(order, values)), now,
                ),
            )

        self._update(order_id, admin_id, change)
        self._metrics.emit("OfflineSaleMarkedPaid", orderId=order_id)
        return self._detail(order_id)

    # --- FR-9: undo a mark-paid (SuperAdmin) ---

    def mark_unpaid(self, order_id: str, admin_id: str, body: dict, now: datetime) -> dict:
        expected = _expected_revision(body.get("expectedRevision"))
        reason = _reason(body.get("reason"))

        def change(order: Order, stock: _Stock) -> OfflineUpdate:
            _require_offline(order, order_id)
            if order.status == OrderStatus.CANCELLED:
                raise OrderCancelledError("This sale has been cancelled")
            if not (
                order.payment_method == PaymentMethod.CREDIT
                and order.payment_status == PaymentStatus.PAID
            ):
                raise NotSettledCreditError("Only a Credit sale marked as paid can be undone")
            _check_revision(order, expected)
            values = {
                **_CLEARED_SETTLEMENT,
                "payment_status": PaymentStatus.UNPAID.value,
                "revision": order.revision + 1,
            }
            return OfflineUpdate(
                values=values,
                items=None,
                change=_change(
                    order, "UNPAID", admin_id, reason,
                    _payment_snapshot(order), _payment_snapshot(_with(order, values)), now,
                ),
            )

        self._update(order_id, admin_id, change)
        return self._detail(order_id)

    # --- helpers ---

    def _offline_or_404(self, order_id: str) -> Order:
        order = self._repo.get(order_id)
        _require_offline(order, order_id)
        return order

    def _update(self, order_id: str, admin_id: str, change) -> None:
        """Runs `change` under the row lock. Its stock movement (if any) is
        revision n+1; undone if the transaction then fails."""
        holder: dict = {}

        def locked(order: Order) -> OfflineUpdate:
            _require_offline(order, order_id)
            stock = holder["stock"] = _Stock(self._inventory, order.id, order.revision + 1, admin_id)
            return change(order, stock)

        try:
            if self._repo.update_offline(order_id, locked) is None:
                raise OrderNotFoundError(f"No offline sale {order_id!r}")
        except InsufficientStockError:
            self._metrics.emit("OfflineSaleShortStock", orderId=order_id)
            raise
        except Exception:
            stock = holder.get("stock")
            if stock is not None and stock.applied:
                self._compensate(order_id, stock.revision, admin_id)
            raise

    def _compensating(self, order_id: str, revision: int, admin_id: str):
        return _CompensatingStock(self, order_id, revision, admin_id)

    def _compensate(self, order_id: str, revision: int, admin_id: str) -> None:
        self._metrics.emit("OfflineCompensation", orderId=order_id, revision=revision)
        try:
            self._inventory.reverse_offline_movement(order_id, revision, admin_id)
        except Exception as exc:  # noqa: BLE001 — the original failure is what the caller sees
            # Runbook: re-send the DELETE for this orderRef and revision.
            self._metrics.emit("OfflineCompensationFailed", orderId=order_id, revision=revision)
            logger.error(
                "offline_sale.compensation_failed",
                extra={"orderId": order_id, "revision": revision, "error": str(exc)},
            )

    def _check_references(
        self, *, customer_sub: str | None, sold_by: str | None, new_products: list[str]
    ) -> None:
        """The checks against User, Identity-auth and Catalog, in parallel."""
        with ThreadPoolExecutor(max_workers=3) as pool:
            customer = pool.submit(self._users.get_account, customer_sub) if customer_sub else None
            admins = pool.submit(self._identity.admin_statuses, [sold_by]) if sold_by else None
            products = (
                pool.submit(self._catalog.active_products, new_products) if new_products else None
            )
            if customer is not None:
                account = customer.result()
                if not (
                    account
                    and account.get("accountType") == _ELIGIBLE_ACCOUNT_TYPE
                    and account.get("status") == _ACTIVE
                ):
                    raise ValidationError(
                        "The customer must be an active B2B customer",
                        {"reason": "CUSTOMER_NOT_ELIGIBLE", "fields": {"customerSub": "not eligible"}},
                    )
            if admins is not None and admins.result().get(sold_by) != _ACTIVE:
                raise ValidationError(
                    "Sold by must be an active portal user",
                    {"reason": "SOLD_BY_UNKNOWN", "fields": {"soldByAdminId": "unknown"}},
                )
            if products is not None:
                active = products.result()
                missing = [p for p in new_products if p not in active]
                if missing:
                    raise ValidationError(
                        "Some products are not available",
                        {"reason": "PRODUCT_UNAVAILABLE", "productIds": missing},
                    )


class _Stock:
    """One Inventory revision for one change; remembers whether it landed."""

    def __init__(self, inventory, order_id: str, revision: int, admin_id: str) -> None:
        self._inventory = inventory
        self.order_id = order_id
        self.revision = revision
        self._admin_id = admin_id
        self.applied = False

    def apply(self, kind: str, moves: list[tuple[str, int]]) -> None:
        self._inventory.apply_offline_movement(
            self.order_id, self.revision, kind, self._admin_id, moves
        )
        self.applied = True


class _CompensatingStock:
    """`with` block for a record: yields the revision-1 `_Stock`, and undoes
    it if the block fails after the movement landed."""

    def __init__(self, service: OfflineSaleService, order_id: str, revision: int, admin_id: str):
        self._service = service
        self._admin_id = admin_id
        self._stock = _Stock(service._inventory, order_id, revision, admin_id)

    def __enter__(self) -> _Stock:
        return self._stock

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is InsufficientStockError:
            self._service._metrics.emit("OfflineSaleShortStock", orderId=self._stock.order_id)
        elif exc_type is not None and self._stock.applied:
            self._service._compensate(self._stock.order_id, self._stock.revision, self._admin_id)
        return False


# --- parsing ---------------------------------------------------------------------


def parse_sale_fields(body: dict, now: datetime) -> SaleFields:
    """FR-1's field rules, except the checks against other services."""
    sold_by = body.get("soldByAdminId")
    if not isinstance(sold_by, str) or not sold_by.strip() or len(sold_by.strip()) > 64:
        raise _field_error("soldByAdminId", "Sold by is required")
    sale_date = _date(body.get("saleDate"), "saleDate")
    if sale_date > now.astimezone(IST).date():
        raise ValidationError(
            "The sale date can't be in the future",
            {"reason": "SALE_DATE_IN_FUTURE", "fields": {"saleDate": "in the future"}},
        )
    method = _method(body.get("paymentMethod"), "paymentMethod", allow_credit=True)
    reference = _reference(body.get("paymentReference"), method)
    return SaleFields(
        sold_by_admin_id=sold_by.strip(),
        sale_date=sale_date,
        payment_method=method,
        payment_reference=reference,
        lines=_lines(body.get("lines")),
    )


def _lines(raw: object) -> tuple[SaleLine, ...]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_LINES:
        raise _field_error("lines", f"A sale needs between 1 and {MAX_LINES} lines")
    lines: list[SaleLine] = []
    seen: set[str] = set()
    for n, line in enumerate(raw):
        if not isinstance(line, dict):
            raise _field_error(f"lines[{n}]", "Each line needs a product, quantity and price")
        product_id = line.get("productId")
        if not isinstance(product_id, str) or not product_id.strip() or len(product_id) > 64:
            raise _field_error(f"lines[{n}].productId", "A product is required")
        quantity = line.get("quantity")
        if not _is_int(quantity) or not 1 <= quantity <= MAX_QUANTITY:
            raise _field_error(
                f"lines[{n}].quantity", f"Quantity must be a whole number from 1 to {MAX_QUANTITY}"
            )
        price = line.get("unitPricePaise")
        if not _is_int(price) or not 0 <= price <= MAX_UNIT_PRICE_PAISE:
            raise _field_error(f"lines[{n}].unitPricePaise", "Price must be a whole number of paise")
        product_id = product_id.strip()
        if product_id in seen:
            raise ValidationError(
                "Each product can appear only once",
                {"reason": "DUPLICATE_PRODUCT", "fields": {f"lines[{n}].productId": "duplicate"}},
            )
        seen.add(product_id)
        lines.append(SaleLine(product_id, quantity, price))
    return tuple(lines)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _date(raw: object, field: str) -> date:
    if not isinstance(raw, str):
        raise _field_error(field, "A date (YYYY-MM-DD) is required")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise _field_error(field, "A date (YYYY-MM-DD) is required") from None


def _method(raw: object, field: str, *, allow_credit: bool) -> PaymentMethod:
    allowed = [m for m in PaymentMethod if allow_credit or m != PaymentMethod.CREDIT]
    if not isinstance(raw, str) or raw not in {m.value for m in allowed}:
        raise _field_error(field, "Must be one of " + ", ".join(m.value for m in allowed))
    return PaymentMethod(raw)


def _reference(raw: object, method: PaymentMethod) -> str | None:
    """D4: required for UPI, bank transfer and cheque; optional otherwise."""
    value = raw.strip() if isinstance(raw, str) else raw
    if value in (None, ""):
        if method in REFERENCE_REQUIRED_METHODS:
            raise ValidationError(
                f"A payment reference is required for {method.value}",
                {"reason": "REFERENCE_REQUIRED", "fields": {"paymentReference": "required"}},
            )
        return None
    if not isinstance(value, str) or not _REFERENCE.match(value):
        raise _field_error("paymentReference", "Use up to 64 letters, digits or symbols")
    return value


def _customer_sub(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > 128:
        raise _field_error("customerSub", "A customer is required")
    return raw.strip()


def _idempotency_key(raw: object) -> str:
    low, high = _KEY_LENGTH
    if not isinstance(raw, str) or not low <= len(raw.strip()) <= high:
        raise _field_error("Idempotency-Key", f"An Idempotency-Key of {low}-{high} characters is required")
    return raw.strip()


def _expected_revision(raw: object) -> int:
    if not _is_int(raw) or raw < 1:
        raise _field_error("expectedRevision", "expectedRevision must be a whole number")
    return raw


def _reason(raw: object) -> str:
    low, high = _REASON_LENGTH
    if not isinstance(raw, str) or not low <= len(raw.strip()) <= high:
        raise _field_error("reason", f"A reason of {low}-{high} characters is required")
    return raw.strip()


def _field_error(field: str, message: str) -> ValidationError:
    return ValidationError(message, {"fields": {field: message}})


# --- state rules -------------------------------------------------------------------


_CLEARED_SETTLEMENT = {
    "settled_via": None,
    "settled_reference": None,
    "settled_on": None,
    "settled_by_admin_id": None,
    "settled_at": None,
}


def _initial_payment_status(method: PaymentMethod) -> PaymentStatus:
    return PaymentStatus.UNPAID if method == PaymentMethod.CREDIT else PaymentStatus.PAID


def _require_offline(order: Order | None, order_id: str) -> None:
    if order is None or not order.is_offline:
        raise OrderNotFoundError(f"No offline sale {order_id!r}")


def _check_open(order: Order, expected: int) -> None:
    if order.status == OrderStatus.CANCELLED:
        raise OrderCancelledError("This sale has been cancelled")
    _check_revision(order, expected)


def _check_revision(order: Order, expected: int) -> None:
    if order.revision != expected:
        raise RevisionConflictError(
            "This sale was changed by someone else; reload it",
            {"currentRevision": order.revision},
        )


def _deltas(old: list[OrderItem], new: tuple[SaleLine, ...]) -> list[tuple[str, int]]:
    """Per product, old quantity − new quantity: negative takes stock out,
    positive returns it (MA-164's sign). Unchanged products are left out."""
    old_qty = {item.product_id: item.quantity for item in old}
    new_qty = {line.product_id: line.quantity for line in new}
    moves = []
    for product_id in list(old_qty) + [p for p in new_qty if p not in old_qty]:
        delta = old_qty.get(product_id, 0) - new_qty.get(product_id, 0)
        if delta:
            moves.append((product_id, delta))
    return moves


def _sale_state(order: Order) -> tuple:
    return (
        order.sold_by_admin_id,
        order.delivery_date,
        order.payment_method,
        order.payment_reference,
        {i.product_id: (i.quantity, i.unit_price_paise) for i in order.items},
    )


def _fields_state(fields: SaleFields) -> tuple:
    return (
        fields.sold_by_admin_id,
        fields.sale_date,
        fields.payment_method,
        fields.payment_reference,
        {l.product_id: (l.quantity, l.unit_price_paise) for l in fields.lines},
    )


_PLAIN_COLUMNS = {
    "sold_by_admin_id", "delivery_date", "payment_reference", "revision",
    "settled_reference", "settled_on", "settled_by_admin_id", "settled_at",
}


def _with(order: Order, values: dict, items: list[OrderItem] | None = None) -> Order:
    """A copy of `order` with column `values` applied, for an after-snapshot."""
    changes = {k: v for k, v in values.items() if k in _PLAIN_COLUMNS}
    if "payment_method" in values:
        changes["payment_method"] = PaymentMethod(values["payment_method"])
    if "payment_status" in values:
        changes["payment_status"] = PaymentStatus(values["payment_status"])
    if "settled_via" in values:
        changes["settled_via"] = PaymentMethod(values["settled_via"]) if values["settled_via"] else None
    if items is not None:
        changes["items"] = items
        changes["amount_paise"] = sum(i.quantity * (i.unit_price_paise or 0) for i in items)
    return replace(order, **changes)


def _snapshot(order: Order) -> dict:
    """The sale's state for a history row (soldBy, saleDate, payment, lines)."""
    return {
        "soldByAdminId": order.sold_by_admin_id,
        "saleDate": order.delivery_date.isoformat(),
        "paymentMethod": order.payment_method.value,
        "paymentReference": order.payment_reference,
        "paymentStatus": order.payment_status.value,
        "totalBeforeGstPaise": order.amount_paise,
        "lines": [
            {"productId": i.product_id, "quantity": i.quantity, "unitPricePaise": i.unit_price_paise}
            for i in order.items
        ],
    }


def _payment_snapshot(order: Order) -> dict:
    return {
        "paymentStatus": order.payment_status.value,
        "settledVia": order.settled_via.value if order.settled_via else None,
        "settledReference": order.settled_reference,
        "settledOn": order.settled_on.isoformat() if order.settled_on else None,
        "settledByAdminId": order.settled_by_admin_id,
    }


def _change(
    order: Order, action: str, admin_id: str, reason: str, before: dict, after: dict, now: datetime
) -> OfflineSaleChange:
    return OfflineSaleChange(
        order_id=order.id,
        revision=order.revision + 1,
        action=action,
        changed_by_admin_id=admin_id,
        reason=reason,
        before=before,
        after=after,
        changed_at=now.astimezone(UTC),
    )

"""MA-37 — checkout's Inventory stock reservation, behind the
`ma-37-inventory-integration` feature flag, and the sweep pass that
commits it at the delivery cut-off. A fake Inventory with real reservation
state (per-product availability, (product, order)-keyed idempotent
reservations) and a real SQLite repository."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from shared.adapters.feature_flags import StaticFeatureFlags

from domain.checkout_service import CheckoutService
from domain.exceptions import (
    CheckoutIncompleteError,
    InsufficientBalanceError,
    InventoryUnavailableError,
    OutOfStockError,
    StockShortError,
    StoredCheckoutFailureError,
)
from domain.feature_flags import INVENTORY_INTEGRATION
from domain.models import FAILURE_OUT_OF_STOCK, OrderStatus, StockState
from domain.sweep_service import SweepService

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 9, 25, 14, 0, tzinfo=IST)  # before the 20:00 cut-off
TOMORROW = date(2026, 9, 26)


class FakeInventoryClient:
    def __init__(self, stock: dict[str, int] | None = None):
        self.available = dict(stock or {})
        self.reservations: dict[tuple[str, str], list] = {}  # key -> [qty, status]
        self.unavailable = False
        self.calls: list[tuple] = []

    def reserve(self, product_id, order_id, quantity, ttl_seconds, correlation_id=""):
        self.calls.append(("reserve", product_id, order_id, quantity, ttl_seconds))
        if self.unavailable:
            raise InventoryUnavailableError("fake down")
        key = (product_id, order_id)
        if key in self.reservations:  # idempotent replay
            return self.reservations[key][1]
        available = self.available.get(product_id, 0)
        if quantity > available:
            raise StockShortError(product_id, requested=quantity, available=available)
        self.available[product_id] = available - quantity
        self.reservations[key] = [quantity, "RESERVED"]
        return "RESERVED"

    def release(self, product_id, order_id, correlation_id=""):
        self.calls.append(("release", product_id, order_id))
        if self.unavailable:
            raise InventoryUnavailableError("fake down")
        reservation = self.reservations.get((product_id, order_id))
        if reservation is None:
            return None
        if reservation[1] == "RESERVED":
            self.available[product_id] += reservation[0]
            reservation[1] = "RELEASED"
        return reservation[1]

    def commit(self, product_id, order_id, correlation_id=""):
        self.calls.append(("commit", product_id, order_id))
        if self.unavailable:
            raise InventoryUnavailableError("fake down")
        reservation = self.reservations.get((product_id, order_id))
        if reservation is None:
            return None
        if reservation[1] == "RESERVED":
            reservation[1] = "COMMITTED"
        return reservation[1]

    def actions(self, kind):
        return [c for c in self.calls if c[0] == kind]


def _one_time(line_id="li-1", product_id="buffalo-milk", quantity=1):
    return {"id": line_id, "productId": product_id, "quantity": quantity,
            "frequency": "ONE_TIME", "startDate": None, "slotId": None}


def _daily(line_id="li-9", product_id="cow-milk", quantity=1):
    return {"id": line_id, "productId": product_id, "quantity": quantity,
            "frequency": "DAILY", "startDate": "2026-09-27", "slotId": "slot-am"}


@pytest.fixture
def inventory():
    return FakeInventoryClient({"buffalo-milk": 10, "cow-milk": 10, "spinach": 2})


@pytest.fixture
def flags():
    return StaticFeatureFlags([INVENTORY_INTEGRATION])


@pytest.fixture
def svc(repo, cart_client, user_client, pricing_client, wallet_client, subscription_client,
        inventory, flags):
    return CheckoutService(
        repo,
        cart_client,
        user_client,
        pricing_client,
        wallet_client,
        subscription_client,
        cutoff_hour_ist=20,
        subscription_min_balance_paise=50_000,
        inventory_client=inventory,
        feature_flags=flags,
    )


def _checkout(svc, key="key-00000001", now=NOW):
    return svc.checkout(
        user_id="user-1",
        idempotency_key=key,
        cart_version=3,
        expected_pay_now_paise=None,
        correlation_id="corr-1",
        now=now,
    )


# --- flag off: the pre-MA-37 behaviour -------------------------------------------


def test_flag_off_makes_no_inventory_calls(svc, repo, cart_client, inventory, flags,
                                           wallet_client):
    flags.set(INVENTORY_INTEGRATION, False)
    cart_client.items = [_one_time()]

    result = _checkout(svc)

    assert result["order"]["status"] == "CONFIRMED"
    assert inventory.calls == []
    assert repo.get(result["order"]["orderId"]).stock_state is None


def test_no_inventory_client_wired_behaves_like_flag_off(
    repo, cart_client, user_client, pricing_client, wallet_client, subscription_client
):
    svc = CheckoutService(
        repo, cart_client, user_client, pricing_client, wallet_client, subscription_client,
        cutoff_hour_ist=20, subscription_min_balance_paise=50_000,
    )
    cart_client.items = [_one_time()]

    assert _checkout(svc)["order"]["status"] == "CONFIRMED"


# --- flag on ------------------------------------------------------------------------


def test_reserves_every_line_before_charging(svc, repo, cart_client, inventory, wallet_client):
    cart_client.items = [_one_time(), _one_time("li-2", "cow-milk", 3)]

    result = _checkout(svc)

    order_id = result["order"]["orderId"]
    assert result["order"]["status"] == "CONFIRMED"
    assert {(c[1], c[3]) for c in inventory.actions("reserve")} == {
        ("buffalo-milk", 1), ("cow-milk", 3)
    }
    assert all(c[2] == order_id for c in inventory.actions("reserve")), "keyed on the order id"
    assert inventory.available == {"buffalo-milk": 9, "cow-milk": 7, "spinach": 2}
    assert repo.get(order_id).stock_state == StockState.RESERVED
    assert inventory.actions("commit") == [], "committed at the cut-off, not now"
    assert len(wallet_client.calls) == 1


def test_reservation_outlives_the_delivery_cutoff(svc, cart_client, inventory):
    cart_client.items = [_one_time()]

    _checkout(svc)

    [(_, _, _, _, ttl)] = inventory.actions("reserve")
    cutoff = datetime(2026, 9, 25, 20, 0, tzinfo=IST)
    # At least a day past the cut-off (the real clock is later than NOW,
    # so the floor applies) — never shorter than an hour.
    assert ttl >= 3600
    assert datetime.now(UTC) + timedelta(seconds=ttl) > cutoff + timedelta(hours=23)


def test_two_lines_of_one_product_reserve_their_combined_quantity(svc, cart_client, inventory):
    cart_client.items = [_one_time("li-1", "cow-milk", 2), _one_time("li-2", "cow-milk", 3)]

    _checkout(svc)

    assert [(c[1], c[3]) for c in inventory.actions("reserve")] == [("cow-milk", 5)]


def test_subscription_only_cart_reserves_nothing(svc, cart_client, inventory):
    cart_client.items = [_daily()]

    _checkout(svc)

    assert inventory.calls == []


def test_out_of_stock_fails_uncharged_and_hands_back_what_was_reserved(
    svc, repo, cart_client, inventory, wallet_client
):
    cart_client.items = [_one_time("li-1", "buffalo-milk", 1), _one_time("li-2", "spinach", 5)]

    with pytest.raises(OutOfStockError) as exc_info:
        _checkout(svc)

    assert exc_info.value.details["items"] == [
        {"productId": "spinach", "requested": 5, "available": 2}
    ]
    assert wallet_client.calls == [], "never charged"
    assert inventory.available["buffalo-milk"] == 10, "the line that did reserve was released"
    order_id = exc_info.value.details["checkoutId"] and repo.get_checkout(
        "user-1", "key-00000001"
    ).order_id
    order = repo.get(order_id)
    assert order.status == OrderStatus.CANCELLED
    assert order.failure_reason == FAILURE_OUT_OF_STOCK
    assert order.stock_state == StockState.RELEASED
    assert cart_client.remove_calls == [], "the cart is left for the customer to fix"


def test_out_of_stock_is_replayed_for_the_same_key(svc, cart_client, inventory):
    cart_client.items = [_one_time("li-1", "spinach", 5)]
    with pytest.raises(OutOfStockError):
        _checkout(svc)

    with pytest.raises(StoredCheckoutFailureError) as exc_info:
        _checkout(svc)

    assert exc_info.value.error_code == "OUT_OF_STOCK"
    assert exc_info.value.http_status == 409
    assert exc_info.value.details["items"][0]["productId"] == "spinach"
    assert len(inventory.actions("reserve")) == 1


def test_out_of_stock_unblocks_a_new_checkout_once_the_cart_is_fixed(svc, cart_client, inventory):
    cart_client.items = [_one_time("li-1", "spinach", 5)]
    with pytest.raises(OutOfStockError):
        _checkout(svc)

    cart_client.items = [_one_time("li-1", "spinach", 2)]
    result = _checkout(svc, key="key-00000002")

    assert result["order"]["status"] == "CONFIRMED"
    assert inventory.available["spinach"] == 0


def test_inventory_down_is_a_retryable_incomplete_and_charges_nothing(
    svc, repo, cart_client, inventory, wallet_client
):
    cart_client.items = [_one_time()]
    inventory.unavailable = True

    with pytest.raises(CheckoutIncompleteError):
        _checkout(svc)
    assert wallet_client.calls == []

    inventory.unavailable = False
    result = _checkout(svc)

    assert result["order"]["status"] == "CONFIRMED"
    assert inventory.available["buffalo-milk"] == 9, "reserved exactly once"


def test_a_resume_after_reserving_does_not_reserve_again(svc, repo, cart_client, inventory,
                                                         wallet_client):
    cart_client.items = [_one_time()]
    wallet_client.raise_unavailable = True
    with pytest.raises(CheckoutIncompleteError):
        _checkout(svc)
    assert len(inventory.actions("reserve")) == 1

    wallet_client.raise_unavailable = False
    _checkout(svc)

    assert len(inventory.actions("reserve")) == 1, "stock_state RESERVED short-circuits"
    assert inventory.available["buffalo-milk"] == 9


def test_declined_payment_releases_the_reservation(svc, repo, cart_client, inventory,
                                                   wallet_client):
    cart_client.items = [_one_time()]
    wallet_client.result_status = "INSUFFICIENT_BALANCE"

    with pytest.raises(InsufficientBalanceError):
        _checkout(svc)

    order_id = repo.get_checkout("user-1", "key-00000001").order_id
    assert repo.get(order_id).stock_state == StockState.RELEASED
    assert inventory.available["buffalo-milk"] == 10


def test_a_checkout_cancelled_at_the_cutoff_releases_its_reservation(
    svc, repo, cart_client, inventory, wallet_client
):
    cart_client.items = [_one_time()]
    wallet_client.raise_unavailable = True  # reserved, charge never lands
    with pytest.raises(CheckoutIncompleteError):
        _checkout(svc)
    checkout = repo.get_checkout("user-1", "key-00000001")
    assert repo.claim_checkout(checkout.id, "sweep:test", 120)
    checkout.claim_owner = "sweep:test"

    after_cutoff = datetime(2026, 9, 25, 20, 5, tzinfo=IST)
    assert svc.cancel_if_cutoff_passed(checkout, after_cutoff) == "cancelled"

    assert repo.get(checkout.order_id).stock_state == StockState.RELEASED
    assert inventory.available["buffalo-milk"] == 10


def test_short_stock_on_an_order_already_charged_is_honoured_not_cancelled(
    svc, repo, cart_client, inventory, wallet_client, flags
):
    # An earlier attempt ran with the flag off and its debit landed but the
    # response was lost; the resume now runs with the flag on and the
    # product has sold out meanwhile. Only a void proves "uncharged" — here
    # Wallet says it's debited, so the order must be confirmed, not
    # cancelled.
    flags.set(INVENTORY_INTEGRATION, False)
    cart_client.items = [_one_time("li-1", "spinach", 5)]
    real_debit = wallet_client.debit

    def debit_then_lose_response(*args):
        real_debit(*args)
        from domain.exceptions import WalletUnavailableError

        raise WalletUnavailableError("response lost")

    wallet_client.debit = debit_then_lose_response
    with pytest.raises(CheckoutIncompleteError):
        _checkout(svc)
    wallet_client.debit = real_debit
    flags.set(INVENTORY_INTEGRATION, True)

    result = _checkout(svc)

    assert result["order"]["status"] == "CONFIRMED"
    assert wallet_client.voided == {}


def test_releasing_survives_an_inventory_outage(svc, repo, cart_client, inventory,
                                                wallet_client):
    cart_client.items = [_one_time()]
    wallet_client.result_status = "INSUFFICIENT_BALANCE"
    real_release = inventory.release

    def release_down(*args, **kwargs):
        raise InventoryUnavailableError("down")

    inventory.release = release_down

    with pytest.raises(InsufficientBalanceError):  # still the customer's real error
        _checkout(svc)
    inventory.release = real_release

    order_id = repo.get_checkout("user-1", "key-00000001").order_id
    assert repo.get(order_id).stock_state == StockState.RELEASED  # Inventory's TTL frees it


# --- sweep: commit at the delivery cut-off -------------------------------------------


class _Metrics:
    def __init__(self):
        self.emitted = []

    def emit(self, name, **dimensions):
        self.emitted.append((name, dimensions))


@pytest.fixture
def sweep(repo, service, wallet_client, svc, inventory):
    return SweepService(
        repo,
        service,
        _Metrics(),
        owner="sweep:test",
        wallet_client=wallet_client,
        charge_deadline_hour_ist=23,
        subscription_order_stale_seconds=900,
        max_attempts=6,
        lease_seconds=120,
        batch_size=50,
        checkout_service=svc,
        inventory_client=inventory,
        cutoff_hour_ist=20,
    )


def test_sweep_commits_reserved_stock_once_the_cutoff_passes(svc, sweep, repo, cart_client,
                                                             inventory):
    cart_client.items = [_one_time()]
    order_id = _checkout(svc)["order"]["orderId"]  # delivers TOMORROW (26 Sep)

    before = sweep.commit_reserved_stock("corr", datetime(2026, 9, 25, 19, 59, tzinfo=IST))
    assert before["committed"] == 0
    assert repo.get(order_id).stock_state == StockState.RESERVED

    after = sweep.commit_reserved_stock("corr", datetime(2026, 9, 25, 20, 0, tzinfo=IST))

    assert after["committed"] == 1
    assert repo.get(order_id).stock_state == StockState.COMMITTED
    assert inventory.reservations[("buffalo-milk", order_id)][1] == "COMMITTED"
    # Nothing left to commit on the next run.
    assert sweep.commit_reserved_stock("corr", datetime(2026, 9, 25, 21, 0, tzinfo=IST)) == {}


def test_sweep_retries_a_commit_while_inventory_is_down(svc, sweep, repo, cart_client, inventory):
    cart_client.items = [_one_time()]
    order_id = _checkout(svc)["order"]["orderId"]
    inventory.unavailable = True

    counts = sweep.commit_reserved_stock("corr", datetime(2026, 9, 25, 21, 0, tzinfo=IST))

    assert counts["inventory_unavailable"] == 1
    assert repo.get(order_id).stock_state == StockState.RESERVED
    inventory.unavailable = False
    assert sweep.commit_reserved_stock("corr", datetime(2026, 9, 25, 21, 5, tzinfo=IST))[
        "committed"
    ] == 1


def test_sweep_ignores_orders_that_never_reserved(svc, sweep, cart_client, inventory, flags):
    flags.set(INVENTORY_INTEGRATION, False)
    cart_client.items = [_one_time()]
    _checkout(svc)

    assert sweep.commit_reserved_stock("corr", datetime(2026, 9, 25, 21, 0, tzinfo=IST)) == {}
    assert inventory.calls == []


def test_sweep_does_not_commit_a_cancelled_order(svc, sweep, repo, cart_client, inventory):
    cart_client.items = [_one_time("li-1", "spinach", 5)]
    with pytest.raises(OutOfStockError):
        _checkout(svc)

    assert sweep.commit_reserved_stock("corr", datetime(2026, 9, 26, 21, 0, tzinfo=IST)) == {}


def test_a_customer_cancel_records_the_reservation_as_released(svc, repo, cart_client, flags):
    from domain.models import RefundState

    cart_client.items = [_one_time()]
    reserved_id = _checkout(svc)["order"]["orderId"]
    flags.set(INVENTORY_INTEGRATION, False)
    cart_client.items = [_one_time()]
    cart_client.cart_version = 3  # the first checkout's clear moved it on
    plain_id = _checkout(svc, key="key-00000002")["order"]["orderId"]

    for order_id in (reserved_id, plain_id):
        assert repo.cancel_by_customer(
            order_id,
            reason=None,
            now=datetime.now(UTC),
            refund_state=RefundState.PENDING,
            outbox_payload={"orderId": order_id},
        )

    # Inventory itself releases on the OrderCancelled event; the row says so.
    assert repo.get(reserved_id).stock_state == StockState.RELEASED
    assert repo.get(plain_id).stock_state is None

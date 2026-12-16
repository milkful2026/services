"""MA-163: offline sale rules (record, edit, cancel, mark paid/unpaid),
stock deltas and compensation, against fakes for the other services and the
real repository on SQLite."""

from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

import adapters.order_repository as order_repository
from adapters.order_repository import offline_sale_changes_table, outbox_table
from domain.exceptions import (
    AlreadyPaidError,
    DependencyUnavailableError,
    InsufficientStockError,
    NotSettledCreditError,
    OrderCancelledError,
    OrderNotFoundError,
    RevisionConflictError,
    ServiceUnavailableError,
    UseOfflineCancelError,
    ValidationError,
)
from domain.offline_sale_service import OfflineSaleService, offline_order_id

# 06:00 UTC on 15 Dec = 11:30 IST, so "today" is 15 Dec in IST.
NOW = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
ADMIN = "adm_ops"
SUPER = "adm_super"


class FakeAccounts:
    def __init__(self):
        self.accounts = {
            "cust-b2b": {"cognitoSub": "cust-b2b", "accountType": "B2B", "status": "Active"},
            "cust-b2c": {"cognitoSub": "cust-b2c", "accountType": "B2C", "status": "Active"},
            "cust-susp": {"cognitoSub": "cust-susp", "accountType": "B2B", "status": "Suspended"},
        }

    def get_account(self, sub):
        return self.accounts.get(sub)


class FakeDirectory:
    def __init__(self):
        self.statuses = {"adm_seller": "Active", "adm_seller2": "Active", "adm_gone": "Deactivated"}
        self.calls = []

    def admin_statuses(self, ids):
        self.calls.append(list(ids))
        return {i: self.statuses[i] for i in ids if i in self.statuses}


class FakeCatalog:
    def __init__(self):
        self.active = {"prod-milk", "prod-curd", "prod-ghee"}
        self.calls = []

    def active_products(self, ids):
        self.calls.append(list(ids))
        return {i for i in ids if i in self.active}


class FakeInventory:
    def __init__(self):
        self.applied = []
        self.reversed = []
        self.short = None
        self.unavailable = False

    def apply_offline_movement(self, order_ref, revision, kind, actor, lines):
        if self.unavailable:
            raise DependencyUnavailableError("fake unavailable")
        if self.short:
            raise InsufficientStockError("short", {"shortLines": self.short})
        self.applied.append((order_ref, revision, kind, actor, list(lines)))

    def reverse_offline_movement(self, order_ref, revision, actor):
        self.reversed.append((order_ref, revision))


class Metrics:
    def __init__(self):
        self.names = []

    def emit(self, name, **_):
        self.names.append(name)


@pytest.fixture
def inventory():
    return FakeInventory()


@pytest.fixture
def catalog():
    return FakeCatalog()


@pytest.fixture
def directory():
    return FakeDirectory()


@pytest.fixture
def metrics():
    return Metrics()


@pytest.fixture
def offline(repo, service, inventory, catalog, directory, metrics):
    return OfflineSaleService(
        repo, FakeAccounts(), directory, catalog, inventory, detail=service.admin_get,
        metrics=metrics,
    )


def _body(**overrides):
    body = {
        "customerSub": "cust-b2b",
        "soldByAdminId": "adm_seller",
        "saleDate": "2026-12-15",
        "paymentMethod": "CASH",
        "paymentReference": None,
        "lines": [
            {"productId": "prod-milk", "quantity": 50, "unitPricePaise": 2500},
            {"productId": "prod-curd", "quantity": 10, "unitPricePaise": 4000},
        ],
    }
    body.update(overrides)
    return body


def _record(offline, key="key-00000001", **overrides):
    detail, _ = offline.record(ADMIN, key, _body(**overrides), NOW)
    return detail


def _reason(exc_info):
    return exc_info.value.details.get("reason")


# --- record -------------------------------------------------------------------------


def test_record_stores_a_confirmed_offline_order_and_takes_stock(offline, repo, inventory, engine):
    detail, created = offline.record(ADMIN, "key-00000001", _body(), NOW)

    assert created is True
    assert (detail["source"], detail["status"], detail["userId"]) == (
        "OFFLINE", "CONFIRMED", "cust-b2b"
    )
    assert detail["amountPaise"] == 50 * 2500 + 10 * 4000
    assert detail["deliveryDate"] == "2026-12-15"
    assert detail["adminCanCancel"] is False
    off = detail["offline"]
    assert (off["soldByAdminId"], off["enteredByAdminId"]) == ("adm_seller", ADMIN)
    assert (off["paymentMethod"], off["paymentStatus"], off["revision"]) == ("CASH", "PAID", 1)
    assert off["totalBeforeGstPaise"] == 165_000
    assert [(l["productId"], l["quantity"], l["unitPricePaise"], l["lineTotalPaise"])
            for l in off["lines"]] == [
        ("prod-milk", 50, 2500, 125_000), ("prod-curd", 10, 4000, 40_000)
    ]
    assert inventory.applied == [
        (detail["orderId"], 1, "SALE", ADMIN, [("prod-milk", -50), ("prod-curd", -10)])
    ]
    with engine.connect() as conn:
        assert conn.execute(select(outbox_table)).fetchall() == []


def test_credit_starts_unpaid_and_other_methods_paid(offline):
    credit = _record(offline, key="key-credit-1", paymentMethod="CREDIT")
    upi = _record(offline, key="key-upi-0001", paymentMethod="UPI", paymentReference="418273")

    assert credit["offline"]["paymentStatus"] == "UNPAID"
    assert upi["offline"]["paymentStatus"] == "PAID"


@pytest.mark.parametrize("method", ["UPI", "BANK_TRANSFER", "CHEQUE"])
def test_reference_required_for_traceable_methods(offline, method):
    with pytest.raises(ValidationError) as exc:
        _record(offline, paymentMethod=method, paymentReference="  ")
    assert _reason(exc) == "REFERENCE_REQUIRED"


@pytest.mark.parametrize("method", ["CASH", "CREDIT"])
def test_reference_optional_for_cash_and_credit(offline, method):
    assert _record(offline, paymentMethod=method)["offline"]["paymentReference"] is None


def test_sale_date_today_in_ist_is_accepted_even_before_utc_midnight(offline):
    # 19:00 UTC on 15 Dec is 00:30 IST on 16 Dec.
    late = datetime(2026, 12, 15, 19, 0, tzinfo=UTC)
    detail, _ = offline.record(ADMIN, "key-ist-0001", _body(saleDate="2026-12-16"), late)
    assert detail["deliveryDate"] == "2026-12-16"

    with pytest.raises(ValidationError) as exc:
        offline.record(ADMIN, "key-ist-0002", _body(saleDate="2026-12-17"), late)
    assert _reason(exc) == "SALE_DATE_IN_FUTURE"


def test_any_past_sale_date_is_allowed(offline):
    assert _record(offline, saleDate="2019-01-31")["deliveryDate"] == "2019-01-31"


@pytest.mark.parametrize("sub", ["cust-b2c", "cust-susp", "cust-unknown"])
def test_customer_must_be_an_active_b2b_account(offline, inventory, sub):
    with pytest.raises(ValidationError) as exc:
        _record(offline, customerSub=sub)
    assert _reason(exc) == "CUSTOMER_NOT_ELIGIBLE"
    assert inventory.applied == []


@pytest.mark.parametrize("seller", ["adm_gone", "adm_nobody"])
def test_sold_by_must_be_an_active_portal_user(offline, seller):
    with pytest.raises(ValidationError) as exc:
        _record(offline, soldByAdminId=seller)
    assert _reason(exc) == "SOLD_BY_UNKNOWN"


def test_inactive_or_unknown_products_are_named(offline, catalog):
    catalog.active.discard("prod-curd")
    with pytest.raises(ValidationError) as exc:
        _record(offline)
    assert _reason(exc) == "PRODUCT_UNAVAILABLE"
    assert exc.value.details["productIds"] == ["prod-curd"]


def test_duplicate_product_is_rejected(offline):
    line = {"productId": "prod-milk", "quantity": 1, "unitPricePaise": 100}
    with pytest.raises(ValidationError) as exc:
        _record(offline, lines=[line, dict(line)])
    assert _reason(exc) == "DUPLICATE_PRODUCT"


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [{"productId": "prod-milk", "quantity": 0, "unitPricePaise": 100}],
        [{"productId": "prod-milk", "quantity": 1.5, "unitPricePaise": 100}],
        [{"productId": "prod-milk", "quantity": True, "unitPricePaise": 100}],
        [{"productId": "prod-milk", "quantity": 1, "unitPricePaise": -1}],
        [{"productId": "", "quantity": 1, "unitPricePaise": 100}],
        [{"productId": f"p{n}", "quantity": 1, "unitPricePaise": 1} for n in range(51)],
    ],
)
def test_bad_lines_are_rejected(offline, lines):
    with pytest.raises(ValidationError) as exc:
        _record(offline, lines=lines)
    assert exc.value.details["fields"]


def test_price_zero_is_allowed(offline):
    detail = _record(offline, lines=[{"productId": "prod-milk", "quantity": 2, "unitPricePaise": 0}])
    assert detail["amountPaise"] == 0


def test_idempotency_key_is_required(offline):
    with pytest.raises(ValidationError):
        offline.record(ADMIN, "short", _body(), NOW)
    with pytest.raises(ValidationError):
        offline.record(ADMIN, None, _body(), NOW)


def test_same_key_replays_without_moving_stock_again(offline, inventory):
    first, created = offline.record(ADMIN, "key-00000001", _body(), NOW)
    # A replay returns the stored sale whatever the body says.
    again, created_again = offline.record(
        ADMIN, "key-00000001", _body(paymentMethod="CREDIT"), NOW
    )

    assert (created, created_again) == (True, False)
    assert again["orderId"] == first["orderId"]
    assert again["offline"]["paymentMethod"] == "CASH"
    assert len(inventory.applied) == 1


def test_order_id_is_deterministic_per_admin_and_key():
    assert offline_order_id("a", "k") == offline_order_id("a", "k")
    assert offline_order_id("a", "k") != offline_order_id("b", "k")
    assert offline_order_id("a", "k").startswith("ord_")


def test_short_stock_stores_nothing(offline, repo, inventory, metrics):
    inventory.short = [{"productId": "prod-milk", "requested": 50, "available": 3}]

    with pytest.raises(InsufficientStockError) as exc:
        _record(offline)

    assert exc.value.details["shortLines"][0]["available"] == 3
    assert repo.get(offline_order_id(ADMIN, "key-00000001")) is None
    assert inventory.reversed == []
    assert "OfflineSaleShortStock" in metrics.names


def test_failed_commit_after_stock_moved_is_compensated(offline, repo, inventory, monkeypatch):
    def broken_insert(conn, order_id, items):
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(order_repository, "_insert_items", broken_insert)

    with pytest.raises(ServiceUnavailableError):
        _record(offline)

    order_id = offline_order_id(ADMIN, "key-00000001")
    assert inventory.reversed == [(order_id, 1)]
    assert repo.get(order_id) is None


def test_inventory_unavailable_is_503_and_nothing_to_compensate(offline, repo, inventory):
    inventory.unavailable = True
    with pytest.raises(DependencyUnavailableError):
        _record(offline)
    assert inventory.reversed == []
    assert repo.get(offline_order_id(ADMIN, "key-00000001")) is None


# --- edit ---------------------------------------------------------------------------


def _edit_body(detail, **overrides):
    off = detail["offline"]
    body = {
        "expectedRevision": off["revision"],
        "reason": "Customer corrected the count",
        "soldByAdminId": off["soldByAdminId"],
        "saleDate": detail["deliveryDate"],
        "paymentMethod": off["paymentMethod"],
        "paymentReference": off["paymentReference"],
        "lines": [
            {k: l[k] for k in ("productId", "quantity", "unitPricePaise")} for l in off["lines"]
        ],
    }
    body.update(overrides)
    return body


def test_edit_moves_stock_by_the_difference_and_keeps_history(offline, inventory, engine):
    sale = _record(offline)
    lines = [
        {"productId": "prod-milk", "quantity": 60, "unitPricePaise": 2500},  # +10 taken
        {"productId": "prod-ghee", "quantity": 2, "unitPricePaise": 50000},  # new line
    ]  # prod-curd removed: 10 returned

    edited = offline.edit(sale["orderId"], SUPER, _edit_body(sale, lines=lines), NOW)

    assert inventory.applied[-1] == (
        sale["orderId"], 2, "EDIT", SUPER,
        [("prod-milk", -10), ("prod-curd", 10), ("prod-ghee", -2)],
    )
    off = edited["offline"]
    assert off["revision"] == 2
    assert edited["amountPaise"] == 60 * 2500 + 2 * 50000
    assert [l["productId"] for l in off["lines"]] == ["prod-milk", "prod-ghee"]
    [change] = off["changes"]
    assert (change["action"], change["changedByAdminId"], change["reason"]) == (
        "EDIT", SUPER, "Customer corrected the count"
    )
    assert len(change["before"]["lines"]) == 2 and change["after"]["totalBeforeGstPaise"] == 250_000


def test_price_only_edit_moves_no_stock(offline, inventory):
    sale = _record(offline)
    lines = [
        {"productId": "prod-milk", "quantity": 50, "unitPricePaise": 2600},
        {"productId": "prod-curd", "quantity": 10, "unitPricePaise": 4000},
    ]

    edited = offline.edit(sale["orderId"], SUPER, _edit_body(sale, lines=lines), NOW)

    assert len(inventory.applied) == 1  # only the original sale
    assert edited["offline"]["revision"] == 2


def test_edit_with_nothing_changed_is_rejected(offline):
    sale = _record(offline)
    with pytest.raises(ValidationError) as exc:
        offline.edit(sale["orderId"], SUPER, _edit_body(sale), NOW)
    assert _reason(exc) == "NO_CHANGES"


def test_stale_revision_is_a_conflict(offline):
    sale = _record(offline)
    offline.edit(sale["orderId"], SUPER, _edit_body(sale, saleDate="2026-12-14"), NOW)

    with pytest.raises(RevisionConflictError) as exc:
        offline.edit(sale["orderId"], SUPER, _edit_body(sale, saleDate="2026-12-13"), NOW)
    assert exc.value.details["currentRevision"] == 2


def test_keeping_a_since_deactivated_seller_and_product_is_allowed(
    offline, directory, catalog
):
    sale = _record(offline)
    directory.statuses["adm_seller"] = "Deactivated"
    catalog.active.discard("prod-milk")
    directory.calls.clear()
    catalog.calls.clear()

    offline.edit(sale["orderId"], SUPER, _edit_body(sale, saleDate="2026-12-14"), NOW)

    assert directory.calls == [] and catalog.calls == []


def test_changing_to_an_inactive_seller_is_rejected(offline):
    sale = _record(offline)
    with pytest.raises(ValidationError) as exc:
        offline.edit(sale["orderId"], SUPER, _edit_body(sale, soldByAdminId="adm_gone"), NOW)
    assert _reason(exc) == "SOLD_BY_UNKNOWN"


def test_edit_payment_method_resets_payment_status(offline):
    sale = _record(offline, paymentMethod="CREDIT")
    offline.mark_paid(
        sale["orderId"], ADMIN,
        {"expectedRevision": 1, "receivedVia": "CASH", "paidOn": "2026-12-15"}, NOW,
    )
    paid = offline.edit(
        sale["orderId"], SUPER,
        _edit_body(offline._detail(sale["orderId"]), paymentMethod="UPI", paymentReference="r-1"),
        NOW,
    )
    assert (paid["offline"]["paymentStatus"], paid["offline"]["settlement"]) == ("PAID", None)

    back = offline.edit(
        sale["orderId"], SUPER,
        _edit_body(paid, paymentMethod="CREDIT", paymentReference=None), NOW,
    )
    assert back["offline"]["paymentStatus"] == "UNPAID"


def test_edit_keeps_payment_status_when_method_unchanged(offline):
    sale = _record(offline, paymentMethod="CREDIT")
    offline.mark_paid(
        sale["orderId"], ADMIN,
        {"expectedRevision": 1, "receivedVia": "CASH", "paidOn": "2026-12-15"}, NOW,
    )
    edited = offline.edit(
        sale["orderId"], SUPER,
        _edit_body(offline._detail(sale["orderId"]), saleDate="2026-12-14"), NOW,
    )
    assert edited["offline"]["paymentStatus"] == "PAID"
    assert edited["offline"]["settlement"]["receivedVia"] == "CASH"


def test_failed_edit_commit_is_compensated(offline, inventory, monkeypatch):
    sale = _record(offline)

    def broken_insert(conn, order_id, items):
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(order_repository, "_insert_items", broken_insert)
    lines = [{"productId": "prod-milk", "quantity": 1, "unitPricePaise": 2500}]

    with pytest.raises(ServiceUnavailableError):
        offline.edit(sale["orderId"], SUPER, _edit_body(sale, lines=lines), NOW)

    assert inventory.reversed == [(sale["orderId"], 2)]
    assert offline._detail(sale["orderId"])["offline"]["revision"] == 1


def test_edit_short_stock_changes_nothing(offline, inventory):
    sale = _record(offline)
    inventory.short = [{"productId": "prod-milk"}]
    lines = [{"productId": "prod-milk", "quantity": 500, "unitPricePaise": 2500}]

    with pytest.raises(InsufficientStockError):
        offline.edit(sale["orderId"], SUPER, _edit_body(sale, lines=lines), NOW)

    assert offline._detail(sale["orderId"])["offline"]["revision"] == 1
    assert inventory.reversed == []


def test_edit_of_a_non_offline_order_is_404(offline, service, repo):
    service.materialize(
        subscription_id="sub-1", user_id="user-1", product_id="prod-1", quantity=1,
        delivery_date=date(2026, 12, 20), correlation_id="c",
    )
    order = repo.get_by_subscription_and_date("sub-1", date(2026, 12, 20))
    with pytest.raises(OrderNotFoundError):
        offline.cancel(order.id, SUPER, {"expectedRevision": 1, "reason": "wrong"}, NOW)


# --- cancel -------------------------------------------------------------------------


def test_cancel_returns_every_line_and_never_touches_a_wallet(
    offline, inventory, wallet_client, engine
):
    sale = _record(offline)

    cancelled = offline.cancel(
        sale["orderId"], SUPER, {"expectedRevision": 1, "reason": "Entered twice"}, NOW
    )

    assert inventory.applied[-1] == (
        sale["orderId"], 2, "CANCEL", SUPER, [("prod-milk", 50), ("prod-curd", 10)]
    )
    assert (cancelled["status"], cancelled["failureReason"], cancelled["refundState"]) == (
        "CANCELLED", "ADMIN_CANCELLED", "NOT_REQUIRED"
    )
    assert (cancelled["cancelledByAdminId"], cancelled["adminCancelNote"]) == (
        SUPER, "Entered twice"
    )
    assert cancelled["offline"]["changes"][0]["action"] == "CANCEL"
    assert wallet_client.refund_calls == [] and wallet_client.calls == []
    with engine.connect() as conn:
        assert conn.execute(select(outbox_table)).fetchall() == []


def test_cancelled_sale_cannot_be_edited_or_cancelled_again(offline):
    sale = _record(offline)
    offline.cancel(sale["orderId"], SUPER, {"expectedRevision": 1, "reason": "Entered twice"}, NOW)

    with pytest.raises(OrderCancelledError):
        offline.cancel(sale["orderId"], SUPER, {"expectedRevision": 2, "reason": "again"}, NOW)
    with pytest.raises(OrderCancelledError):
        offline.edit(sale["orderId"], SUPER, _edit_body(sale, expectedRevision=2), NOW)


@pytest.mark.parametrize("reason", [None, "", "ab", "x" * 501])
def test_cancel_needs_a_reason(offline, reason):
    sale = _record(offline)
    with pytest.raises(ValidationError):
        offline.cancel(sale["orderId"], SUPER, {"expectedRevision": 1, "reason": reason}, NOW)


# --- mark paid / unpaid -----------------------------------------------------------------


def _paid_body(**overrides):
    body = {"expectedRevision": 1, "receivedVia": "UPI", "paymentReference": "4182", "paidOn": "2026-12-15"}
    body.update(overrides)
    return body


def test_mark_paid_settles_a_credit_sale_without_moving_stock(offline, inventory):
    sale = _record(offline, paymentMethod="CREDIT")

    paid = offline.mark_paid(sale["orderId"], ADMIN, _paid_body(), NOW)

    off = paid["offline"]
    assert (off["paymentMethod"], off["paymentStatus"], off["revision"]) == ("CREDIT", "PAID", 2)
    assert off["settlement"] == {
        "receivedVia": "UPI", "reference": "4182", "paidOn": "2026-12-15",
        "settledByAdminId": ADMIN, "settledAt": off["settlement"]["settledAt"],
    }
    [change] = off["changes"]
    assert (change["action"], change["reason"]) == ("PAID", "Marked as paid")
    assert change["before"]["paymentStatus"] == "UNPAID"
    assert change["after"]["settledVia"] == "UPI"
    assert len(inventory.applied) == 1


def test_mark_paid_on_a_paid_sale_is_409(offline):
    sale = _record(offline)  # CASH: paid at sale
    with pytest.raises(AlreadyPaidError):
        offline.mark_paid(sale["orderId"], ADMIN, _paid_body(), NOW)


def test_mark_paid_on_a_cancelled_sale_is_409(offline):
    sale = _record(offline, paymentMethod="CREDIT")
    offline.cancel(sale["orderId"], SUPER, {"expectedRevision": 1, "reason": "Entered twice"}, NOW)
    with pytest.raises(OrderCancelledError):
        offline.mark_paid(sale["orderId"], ADMIN, _paid_body(expectedRevision=2), NOW)


def test_mark_paid_rules(offline):
    sale = _record(offline, paymentMethod="CREDIT", saleDate="2026-12-10")
    order_id = sale["orderId"]

    with pytest.raises(ValidationError):
        offline.mark_paid(order_id, ADMIN, _paid_body(receivedVia="CREDIT"), NOW)
    with pytest.raises(ValidationError) as exc:
        offline.mark_paid(order_id, ADMIN, _paid_body(paymentReference=None), NOW)
    assert _reason(exc) == "REFERENCE_REQUIRED"
    for paid_on in ("2026-12-09", "2026-12-16"):
        with pytest.raises(ValidationError) as exc:
            offline.mark_paid(order_id, ADMIN, _paid_body(paidOn=paid_on), NOW)
        assert _reason(exc) == "PAID_ON_OUT_OF_RANGE"
    with pytest.raises(RevisionConflictError):
        offline.mark_paid(order_id, ADMIN, _paid_body(expectedRevision=5), NOW)

    paid = offline.mark_paid(
        order_id, ADMIN, _paid_body(receivedVia="CASH", paymentReference=None, paidOn="2026-12-10"),
        NOW,
    )
    assert paid["offline"]["settlement"]["reference"] is None


def test_mark_unpaid_clears_the_settlement(offline):
    sale = _record(offline, paymentMethod="CREDIT")
    offline.mark_paid(sale["orderId"], ADMIN, _paid_body(), NOW)

    unpaid = offline.mark_unpaid(
        sale["orderId"], SUPER, {"expectedRevision": 2, "reason": "Cheque bounced"}, NOW
    )

    off = unpaid["offline"]
    assert (off["paymentStatus"], off["settlement"], off["revision"]) == ("UNPAID", None, 3)
    assert off["changes"][-1]["action"] == "UNPAID"
    assert off["changes"][-1]["reason"] == "Cheque bounced"


def test_mark_unpaid_only_undoes_a_settled_credit_sale(offline):
    cash = _record(offline, key="key-cash-0001")
    credit = _record(offline, key="key-credit-01", paymentMethod="CREDIT")

    for sale in (cash, credit):
        with pytest.raises(NotSettledCreditError):
            offline.mark_unpaid(
                sale["orderId"], SUPER, {"expectedRevision": 1, "reason": "Cheque bounced"}, NOW
            )


# --- exclusions (FR-6) ---------------------------------------------------------------


def test_offline_sales_are_invisible_to_the_customer(offline, service):
    sale = _record(offline)

    assert service.list_for_user("cust-b2b", None, None, None)["items"] == []
    with pytest.raises(OrderNotFoundError):
        service.get(sale["orderId"], "cust-b2b")
    with pytest.raises(OrderNotFoundError):
        service.cancel(sale["orderId"], "cust-b2b", None, NOW, "c")


def test_wallet_admin_cancel_refuses_an_offline_sale(offline, service, wallet_client):
    sale = _record(offline)
    with pytest.raises(UseOfflineCancelError):
        service.admin_cancel(sale["orderId"], ADMIN, "wrong button", NOW, "c")
    assert wallet_client.refund_calls == []


def test_admin_cancel_still_refuses_after_an_offline_cancel(offline, service):
    sale = _record(offline)
    offline.cancel(sale["orderId"], SUPER, {"expectedRevision": 1, "reason": "Entered twice"}, NOW)
    with pytest.raises(UseOfflineCancelError):
        service.admin_cancel(sale["orderId"], ADMIN, "again", NOW, "c")


# --- admin list (FR-5, FR-10) -----------------------------------------------------------


def _list(service, **kw):
    args = dict(
        status=None, source=None, user_id=None, order_id=None, delivery_from=None,
        delivery_to=None, page=1, page_size=20,
    )
    args.update(kw)
    return service.admin_list(**args)


def test_admin_list_filters_offline_sales_and_sums_unpaid(offline, service):
    service.materialize(
        subscription_id="sub-1", user_id="user-1", product_id="prod-1", quantity=1,
        delivery_date=date(2026, 12, 20), correlation_id="c",
    )
    _record(offline, key="key-cash-0001")
    for n in range(3):
        _record(
            offline, key=f"key-credit-{n:02d}", paymentMethod="CREDIT",
            lines=[{"productId": "prod-milk", "quantity": 1, "unitPricePaise": 1000 * (n + 1)}],
        )

    offline_only = _list(service, source="OFFLINE")
    without = _list(service, exclude_source="OFFLINE")
    unpaid_page = _list(service, payment_status="UNPAID", page_size=2)

    assert offline_only["total"] == 4
    assert {i["source"] for i in without["items"]} == {"SUBSCRIPTION"}
    assert (unpaid_page["total"], len(unpaid_page["items"])) == (3, 2)
    assert unpaid_page["totalAmountPaise"] == 6000  # every matching row, not just this page
    assert {i["paymentStatus"] for i in unpaid_page["items"]} == {"UNPAID"}
    assert unpaid_page["items"][0]["paymentMethod"] == "CREDIT"
    assert "totalAmountPaise" not in offline_only


def test_admin_list_rejects_unknown_filters(service):
    with pytest.raises(ValidationError):
        _list(service, exclude_source="OFFLINE,BOGUS")
    with pytest.raises(ValidationError):
        _list(service, payment_status="SOMETIMES")


def test_history_rows_are_numbered_by_revision(offline, engine):
    sale = _record(offline, paymentMethod="CREDIT")
    offline.mark_paid(sale["orderId"], ADMIN, _paid_body(), NOW)
    offline.mark_unpaid(sale["orderId"], SUPER, {"expectedRevision": 2, "reason": "bounced"}, NOW)

    with engine.connect() as conn:
        rows = conn.execute(
            select(offline_sale_changes_table.c.revision, offline_sale_changes_table.c.action)
            .order_by(offline_sale_changes_table.c.revision)
        ).fetchall()
    assert [tuple(r) for r in rows] == [(2, "PAID"), (3, "UNPAID")]

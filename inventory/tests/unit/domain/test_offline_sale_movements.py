"""MA-164 — offline sale stock movements, end to end through
InventoryStockService and the real repository on the SQLite test double,
plus the two internal routes through FastAPI's TestClient."""

from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from adapters.stock_repository import (
    SqlAlchemyStockRepository,
    inventory_audit_log_table,
    stock_batches_table,
)
from domain.exceptions import (
    IdempotencyConflictError,
    InsufficientStockError,
    LaterRevisionExistsError,
    ValidationError,
)
from domain.inventory_stock_service import InventoryStockService
from handlers.app import app
from handlers.dependencies import get_inventory_stock_service
from tests.conftest import seed_batch, seed_stock


class FakePublisher:
    def __init__(self):
        self.stock_changed: list = []
        self.low_stock: list = []

    def publish_stock_changed(self, summary):
        self.stock_changed.append(summary)

    def publish_low_stock(self, summary):
        self.low_stock.append(summary)


@pytest.fixture
def publisher():
    return FakePublisher()


@pytest.fixture
def service(stock_engine, publisher):
    return InventoryStockService(SqlAlchemyStockRepository(stock_engine), publisher)


def _stock(service, product_id):
    stock, _ = service._repository.get_stock_with_next_batch(product_id)
    return stock


def _batches(engine, product_id):
    with engine.connect() as conn:
        rows = conn.execute(
            select(stock_batches_table)
            .where(stock_batches_table.c.product_id == product_id)
            .order_by(stock_batches_table.c.received_at)
        ).fetchall()
    return {r.id: r.quantity for r in rows}


def _audit_reasons(engine, product_id):
    with engine.connect() as conn:
        rows = conn.execute(
            select(inventory_audit_log_table)
            .where(inventory_audit_log_table.c.product_id == product_id)
        ).fetchall()
    return sorted(r.reason for r in rows)


def _sale(service, lines, order_ref="ord_1", revision=1, kind="SALE"):
    return service.apply_offline_movement(
        order_ref, revision, kind, "adm_1",
        [{"productId": p, "delta": d} for p, d in lines],
    )


@pytest.fixture
def two_products(stock_engine):
    """p1: 20 on hand in two batches (older expiry first); p2: 5 on hand."""
    seed_stock(stock_engine, "p1", on_hand=20)
    seed_batch(stock_engine, "p1", id="b-old", quantity=8, expiry_date=date(2027, 1, 1),
               received_at=datetime(2026, 12, 1, tzinfo=UTC))
    seed_batch(stock_engine, "p1", id="b-new", quantity=12, expiry_date=date(2027, 2, 1),
               received_at=datetime(2026, 12, 5, tzinfo=UTC))
    seed_stock(stock_engine, "p2", on_hand=5)
    seed_batch(stock_engine, "p2", id="b-p2", quantity=5)


# --- FR-1 / FR-2: apply --------------------------------------------------


def test_sale_takes_stock_from_oldest_expiry_first(service, stock_engine, two_products):
    result = _sale(service, [("p1", -10), ("p2", -2)])

    assert not result.replayed
    assert _stock(service, "p1").on_hand == 10
    assert _stock(service, "p2").on_hand == 3
    assert _batches(stock_engine, "p1") == {"b-old": 0, "b-new": 10}
    assert _audit_reasons(stock_engine, "p1") == ["offline_sale: ord_1"]
    assert {line.product_id: line.on_hand_after for line in result.lines} == {"p1": 10, "p2": 3}


def test_short_stock_lists_every_short_line_and_changes_nothing(
    service, stock_engine, two_products
):
    with pytest.raises(InsufficientStockError) as exc:
        _sale(service, [("p1", -25), ("p2", -9), ("p3", -1)])

    assert exc.value.details["shortLines"] == [
        {"productId": "p1", "requested": 25, "available": 20},
        {"productId": "p2", "requested": 9, "available": 5},
        {"productId": "p3", "requested": 1, "available": 0},
    ]
    assert _stock(service, "p1").on_hand == 20
    assert _audit_reasons(stock_engine, "p1") == []


def test_reserved_stock_is_not_available_to_offline_sales(service, stock_engine):
    seed_stock(stock_engine, "p1", on_hand=10, reserved=7)

    with pytest.raises(InsufficientStockError) as exc:
        _sale(service, [("p1", -4)])

    assert exc.value.details["shortLines"][0]["available"] == 3


def test_selling_switched_off_still_allows_offline_sale(service, stock_engine, publisher):
    # D12: the selling switch controls app selling, not physical stock.
    seed_stock(stock_engine, "p1", on_hand=10, low_stock_threshold=8, selling_enabled=False)

    _sale(service, [("p1", -6)])

    assert _stock(service, "p1").on_hand == 4
    assert publisher.stock_changed[-1].available == 0  # app still sees none
    assert publisher.low_stock == []  # no false low-stock crossing


def test_low_stock_crossing_is_published(service, stock_engine, publisher):
    seed_stock(stock_engine, "p1", on_hand=12, low_stock_threshold=10)

    _sale(service, [("p1", -5)])

    assert [s.product_id for s in publisher.low_stock] == ["p1"]


def test_scheduled_batches_are_not_drawn(service, stock_engine):
    seed_stock(stock_engine, "p1", on_hand=10)
    seed_batch(stock_engine, "p1", id="b-now", quantity=4)
    seed_batch(stock_engine, "p1", id="b-later", quantity=6,
               available_from=date.today() + timedelta(days=3))

    _sale(service, [("p1", -6)])

    # 4 from the batch available now; the other 2 recorded without a batch.
    assert _batches(stock_engine, "p1") == {"b-now": 0, "b-later": 6}
    assert _stock(service, "p1").on_hand == 4


# --- FR-4: idempotency ----------------------------------------------------


def test_replay_with_same_lines_moves_nothing(service, stock_engine, two_products):
    _sale(service, [("p1", -3)])
    again = _sale(service, [("p1", -3)])

    assert again.replayed
    assert _stock(service, "p1").on_hand == 17
    assert _audit_reasons(stock_engine, "p1") == ["offline_sale: ord_1"]


def test_replay_with_different_lines_conflicts(service, two_products):
    _sale(service, [("p1", -3)])

    with pytest.raises(IdempotencyConflictError):
        _sale(service, [("p1", -4)])


# --- edit / cancel and the return rules ------------------------------------


def test_edit_and_cancel_return_stock_to_the_batches_it_came_from(
    service, stock_engine, two_products
):
    _sale(service, [("p1", -10)])  # b-old 8 -> 0, b-new 12 -> 10
    # Newest draw first: b-new gets back the 2 it gave, b-old the other 2.
    _sale(service, [("p1", 4)], revision=2, kind="EDIT")
    assert _batches(stock_engine, "p1") == {"b-old": 2, "b-new": 12}
    assert _stock(service, "p1").on_hand == 14

    _sale(service, [("p1", 6)], revision=3, kind="CANCEL")
    assert _batches(stock_engine, "p1") == {"b-old": 8, "b-new": 12}
    assert _stock(service, "p1").on_hand == 20
    assert _audit_reasons(stock_engine, "p1") == [
        "offline_sale: ord_1",
        "offline_sale_cancel: ord_1",
        "offline_sale_edit: ord_1 r2",
    ]


def test_cannot_return_more_than_the_sale_took(service, two_products):
    _sale(service, [("p1", -5)])

    with pytest.raises(ValidationError) as exc:
        _sale(service, [("p1", 6)], revision=2, kind="CANCEL")

    assert exc.value.details["reason"] == "RETURN_EXCEEDS_TAKEN"


def test_revision_numbers_may_have_gaps(service, two_products):
    # A payment-only edit (Order revision 2) never reaches Inventory.
    _sale(service, [("p1", -5)])
    _sale(service, [("p1", 5)], revision=3, kind="CANCEL")

    assert _stock(service, "p1").on_hand == 20


# --- FR-3: reversal --------------------------------------------------------


def test_reversal_restores_exact_batches_and_is_idempotent(
    service, stock_engine, two_products
):
    _sale(service, [("p1", -10), ("p2", -5)])

    first = service.reverse_offline_movement("ord_1", 1, "adm_1")
    second = service.reverse_offline_movement("ord_1", 1, "adm_1")

    assert first.reversed and not second.reversed
    assert _batches(stock_engine, "p1") == {"b-old": 8, "b-new": 12}
    assert _stock(service, "p1").on_hand == 20
    assert _stock(service, "p2").on_hand == 5
    assert "offline_sale_reversal: ord_1 r1" in _audit_reasons(stock_engine, "p1")


def test_reversed_revision_can_be_applied_again(service, two_products):
    _sale(service, [("p1", -3)])
    service.reverse_offline_movement("ord_1", 1, "adm_1")

    again = _sale(service, [("p1", -3)])

    assert not again.replayed
    assert _stock(service, "p1").on_hand == 17


def test_only_latest_revision_can_be_reversed(service, two_products):
    _sale(service, [("p1", -5)])
    _sale(service, [("p1", 2)], revision=2, kind="EDIT")

    with pytest.raises(LaterRevisionExistsError):
        service.reverse_offline_movement("ord_1", 1, "adm_1")


def test_reversing_a_return_clamps_when_stock_was_sold_meanwhile(
    service, stock_engine, two_products
):
    _sale(service, [("p2", -5)])  # p2 now 0
    _sale(service, [("p2", 5)], revision=2, kind="CANCEL")  # p2 back to 5
    _sale(service, [("p2", -4)], order_ref="ord_2")  # someone else takes 4

    result = service.reverse_offline_movement("ord_1", 2, "adm_1")

    assert result.clamped == [{"productId": "p2", "shortfall": 4}]
    assert _stock(service, "p2").on_hand == 0


# --- request validation ----------------------------------------------------


@pytest.mark.parametrize(
    "revision, kind, lines, reason",
    [
        (1, "EDIT", [{"productId": "p1", "delta": -1}], "KIND_REVISION_MISMATCH"),
        (2, "SALE", [{"productId": "p1", "delta": -1}], "KIND_REVISION_MISMATCH"),
        (1, "SALE", [{"productId": "p1", "delta": 0}], "ZERO_DELTA"),
        (1, "SALE", [{"productId": "p1", "delta": -1}] * 2, "DUPLICATE_PRODUCT"),
        (1, "SALE", [{"productId": f"p{i}", "delta": -1} for i in range(51)], "TOO_MANY_LINES"),
        (1, "SALE", [], "NO_LINES"),
        (1, "OTHER", [{"productId": "p1", "delta": -1}], "INVALID_KIND"),
        (1, "SALE", [{"productId": "p1", "delta": "-1"}], "INVALID_LINE"),
    ],
)
def test_invalid_requests_are_rejected(service, revision, kind, lines, reason):
    with pytest.raises(ValidationError) as exc:
        service.apply_offline_movement("ord_1", revision, kind, "adm_1", lines)

    assert exc.value.details["reason"] == reason


def test_return_of_unknown_product_is_rejected(service, stock_engine):
    with pytest.raises(ValidationError) as exc:
        _sale(service, [("nope", 1)], revision=2, kind="CANCEL")

    assert exc.value.details["reason"] == "UNKNOWN_PRODUCT"


# --- routes -----------------------------------------------------------------


@pytest.fixture
def client(service):
    app.dependency_overrides[get_inventory_stock_service] = lambda: service
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_routes_apply_short_and_reverse(client, two_products):
    url = "/v1/inventory/offline-sales/ord_9/revisions/1"
    ok = client.post(url, json={"kind": "SALE", "actorAdminId": "adm_1",
                                "lines": [{"productId": "p1", "delta": -2}]})
    assert ok.status_code == 200
    assert ok.json()["data"]["lines"] == [
        {"productId": "p1", "delta": -2, "onHandAfter": 18, "availableAfter": 18}
    ]

    short = client.post("/v1/inventory/offline-sales/ord_10/revisions/1",
                        json={"kind": "SALE", "actorAdminId": "adm_1",
                              "lines": [{"productId": "p2", "delta": -9}]})
    assert short.status_code == 409
    assert short.json()["data"]["errorCode"] == "INSUFFICIENT_STOCK"
    assert short.json()["data"]["shortLines"][0]["available"] == 5

    reversed_ = client.request("DELETE", url, json={"actorAdminId": "adm_1"})
    assert reversed_.status_code == 200
    assert reversed_.json()["data"]["reversed"] is True


def test_route_validation_is_400_not_422(client):
    bad = client.post("/v1/inventory/offline-sales/ord_9/revisions/1",
                      json={"kind": "SALE", "lines": "nope"})
    assert bad.status_code == 400
    assert bad.json()["data"]["errorCode"] == "VALIDATION_ERROR"

    bad_rev = client.post("/v1/inventory/offline-sales/ord_9/revisions/x",
                          json={"kind": "SALE", "actorAdminId": "a", "lines": []})
    assert bad_rev.status_code == 400

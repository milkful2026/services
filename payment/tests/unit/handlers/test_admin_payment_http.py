"""Admin portal Transactions > Payments: GET /admin/payments[/{id}]."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from adapters.payment_repository import payment_events_table, payments_table
from handlers.app import app
from handlers.dependencies import get_payment_service


@pytest.fixture
def client(service, engine):
    get_payment_service.cache_clear()
    app.dependency_overrides[get_payment_service] = lambda: service
    yield TestClient(app)
    app.dependency_overrides.clear()


def _admin(pages="orders,transactions"):
    return {"X-Admin-Id": "admin-7", "X-Admin-Roles": "Ops", "X-Admin-Pages": pages}


def _payment(engine, pid, user_id, status, created_at, amount_paise=50000, **extra):
    with engine.begin() as conn:
        conn.execute(
            payments_table.insert().values(
                id=pid, user_id=user_id, purpose="WALLET_RECHARGE", amount_paise=amount_paise,
                currency="INR", status=status, idempotency_key=f"k-{pid}",
                correlation_id="c", created_at=created_at, updated_at=created_at, **extra,
            )
        )


@pytest.fixture
def payments(engine):
    # 2026-12-05 20:00 UTC is 2026-12-06 01:30 IST.
    _payment(engine, "pay_1", "user-1", "CONFIRMED", datetime(2026, 12, 5, 20, 0, tzinfo=UTC),
             method="UPI", razorpay_signature="secret-signature")
    _payment(engine, "pay_2", "user-2", "FAILED", datetime(2026, 12, 6, 5, 0, tzinfo=UTC),
             failure_code="BAD_REQUEST_ERROR", failure_reason="Payment declined")
    _payment(engine, "pay_3", "user-1", "CREATED", datetime(2026, 12, 7, 5, 0, tzinfo=UTC))
    with engine.begin() as conn:
        conn.execute(
            payment_events_table.insert().values(
                payment_id="pay_1", source="webhook",
                raw_payload={"payload": {"payment": {"entity": {"contact": "+919800000000"}}}},
                received_at=datetime(2026, 12, 5, 20, 1, tzinfo=UTC),
            )
        )


def test_lists_newest_first_with_filters(client, payments):
    everything = client.get("/admin/payments", headers=_admin()).json()["data"]
    assert [p["paymentId"] for p in everything["items"]] == ["pay_3", "pay_2", "pay_1"]
    assert everything["total"] == 3

    failed = client.get("/admin/payments?status=FAILED", headers=_admin()).json()["data"]
    assert [(p["paymentId"], p["failureCode"]) for p in failed["items"]] == [
        ("pay_2", "BAD_REQUEST_ERROR")
    ]

    user_1 = client.get("/admin/payments?userId=user-1", headers=_admin()).json()["data"]
    assert [p["paymentId"] for p in user_1["items"]] == ["pay_3", "pay_1"]

    on_the_6th = client.get(
        "/admin/payments?from=2026-12-06&to=2026-12-06", headers=_admin()
    ).json()["data"]
    assert sorted(p["paymentId"] for p in on_the_6th["items"]) == ["pay_1", "pay_2"]

    paged = client.get("/admin/payments?page=2&pageSize=2", headers=_admin()).json()["data"]
    assert [p["paymentId"] for p in paged["items"]] == ["pay_1"]


def test_detail_has_events_but_never_their_payload_or_the_signature(client, payments):
    response = client.get("/admin/payments/pay_1", headers=_admin())

    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["userId"], data["method"], data["status"]) == ("user-1", "UPI", "CONFIRMED")
    assert [e["source"] for e in data["events"]] == ["webhook"]
    assert "+919800000000" not in response.text
    assert "secret-signature" not in response.text
    assert client.get("/admin/payments/pay_x", headers=_admin()).status_code == 404


def _ids(client, query):
    data = client.get(f"/admin/payments?{query}", headers=_admin()).json()["data"]
    return [p["paymentId"] for p in data["items"]]


def test_sorts_by_a_column_either_way(client, payments):
    assert _ids(client, "sortBy=createdAt&sortDir=asc") == ["pay_1", "pay_2", "pay_3"]
    # Alphabetical by status code; CONFIRMED < CREATED < FAILED.
    assert _ids(client, "sortBy=status&sortDir=asc") == ["pay_1", "pay_3", "pay_2"]
    assert _ids(client, "sortBy=status&sortDir=desc") == ["pay_2", "pay_3", "pay_1"]
    # No method yet sorts last both ways; ties break on created_at, same direction.
    assert _ids(client, "sortBy=method&sortDir=asc") == ["pay_1", "pay_2", "pay_3"]
    assert _ids(client, "sortBy=method&sortDir=desc") == ["pay_1", "pay_3", "pay_2"]


def test_sorts_by_amount_across_pages(client, engine):
    for pid, amount, day in [("pay_a", 20000, 1), ("pay_b", 5000, 2), ("pay_c", 90000, 3)]:
        _payment(engine, pid, "user-1", "CONFIRMED", datetime(2026, 12, day, 5, tzinfo=UTC),
                 amount_paise=amount)

    assert _ids(client, "sortBy=amountPaise&sortDir=desc") == ["pay_c", "pay_a", "pay_b"]
    first = _ids(client, "sortBy=amountPaise&sortDir=asc&pageSize=2")
    second = _ids(client, "sortBy=amountPaise&sortDir=asc&pageSize=2&page=2")
    assert first + second == ["pay_b", "pay_a", "pay_c"]


@pytest.mark.parametrize(
    "query",
    [
        "status=PAID",
        "purpose=GIFT",
        "page=0",
        "pageSize=101",
        "from=2026-12-07&to=2026-12-06",
        "sortBy=userId",
        "sortDir=up",
    ],
)
def test_bad_filters_are_400(client, payments, query):
    response = client.get(f"/admin/payments?{query}", headers=_admin())

    assert response.status_code == 400
    assert response.json()["data"]["errorCode"] == "VALIDATION_ERROR"


def test_needs_the_transactions_page(client, payments):
    assert client.get("/admin/payments").status_code == 401
    assert client.get("/admin/payments", headers=_admin(pages="orders")).status_code == 403
    assert client.get("/admin/payments/pay_1", headers=_admin(pages="orders")).status_code == 403

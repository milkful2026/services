"""Admin portal Transactions > Wallet: GET /admin/wallet/transactions."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from adapters.wallet_repository import ledger_entries_table
from handlers.app import app
from handlers.dependencies import get_wallet_service
from tests.conftest import seed_wallet


@pytest.fixture
def client(service, engine):
    get_wallet_service.cache_clear()
    app.dependency_overrides[get_wallet_service] = lambda: service
    yield TestClient(app)
    app.dependency_overrides.clear()


def _admin(pages="orders,transactions"):
    return {"X-Admin-Id": "admin-7", "X-Admin-Roles": "Ops", "X-Admin-Pages": pages}


def _entry(engine, wallet_id, type_, amount, balance, ref, created_at):
    with engine.begin() as conn:
        conn.execute(
            ledger_entries_table.insert().values(
                wallet_id=wallet_id, type=type_, amount_paise=amount,
                balance_after_paise=balance, ref=ref, correlation_id=None,
                created_at=created_at,
            )
        )


def _at(year, month, day, hour):
    return datetime(year, month, day, hour, 0, tzinfo=UTC)


@pytest.fixture
def ledger(engine):
    seed_wallet(engine, user_id="user-1", wallet_id="wal_1")
    seed_wallet(engine, user_id="user-2", wallet_id="wal_2")
    # 2026-12-05 20:00 UTC is 2026-12-06 01:30 IST.
    _entry(engine, "wal_1", "RECHARGE", 50000, 50000, "rzp:1", _at(2026, 12, 5, 20))
    _entry(engine, "wal_1", "ORDER_DEBIT", -6000, 44000, "order:o1", _at(2026, 12, 6, 5))
    _entry(engine, "wal_2", "RECHARGE", 10000, 10000, "rzp:2", _at(2026, 12, 7, 5))


def test_lists_every_customers_entries_newest_first(client, ledger):
    response = client.get("/admin/wallet/transactions", headers=_admin())

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total"] == 5  # 3 entries + 2 opening entries
    first = data["items"][0]
    assert (first["userId"], first["type"], first["amountPaise"], first["ref"]) == (
        "user-2", "RECHARGE", 10000, "rzp:2"
    )
    assert first["description"]


def test_filters_by_type_customer_and_ist_day(client, ledger):
    by_type = client.get(
        "/admin/wallet/transactions?types=RECHARGE,ORDER_DEBIT&userId=user-1", headers=_admin()
    ).json()["data"]
    assert [i["ref"] for i in by_type["items"]] == ["order:o1", "rzp:1"]

    # IST calendar days: rzp:1 (01:30 IST on the 6th) and order:o1 are on the 6th.
    on_the_6th = client.get(
        "/admin/wallet/transactions?from=2026-12-06&to=2026-12-06&types=RECHARGE,ORDER_DEBIT",
        headers=_admin(),
    ).json()["data"]
    assert sorted(i["ref"] for i in on_the_6th["items"]) == ["order:o1", "rzp:1"]


def test_pages(client, ledger):
    page = client.get("/admin/wallet/transactions?page=2&pageSize=2", headers=_admin())

    data = page.json()["data"]
    assert (data["total"], len(data["items"]), data["page"]) == (5, 2, 2)


@pytest.mark.parametrize(
    "query", ["types=BOGUS", "page=0", "pageSize=500", "from=2026-12-07&to=2026-12-06"]
)
def test_bad_filters_are_400(client, ledger, query):
    response = client.get(f"/admin/wallet/transactions?{query}", headers=_admin())

    assert response.status_code == 400
    assert response.json()["data"]["errorCode"] == "VALIDATION_ERROR"


def test_needs_the_transactions_page(client, ledger):
    assert client.get("/admin/wallet/transactions").status_code == 401
    forbidden = client.get("/admin/wallet/transactions", headers=_admin(pages="orders"))
    assert forbidden.status_code == 403
    assert forbidden.json()["data"]["errorCode"] == "FORBIDDEN"

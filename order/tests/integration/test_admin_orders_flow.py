"""Admin portal Orders routes over HTTP: page-based access, list, detail
and cancel (real clock, so orders are delivered a few days out)."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from domain.cutoff import IST
from handlers.app import app
from handlers.dependencies import get_order_service


@pytest.fixture
def client(service):
    get_order_service.cache_clear()
    app.dependency_overrides[get_order_service] = lambda: service
    yield TestClient(app)
    app.dependency_overrides.clear()


def _admin(pages="orders,transactions"):
    return {"X-Admin-Id": "admin-7", "X-Admin-Roles": "Ops", "X-Admin-Pages": pages}


def _confirmed(service, repo):
    delivery = datetime.now(UTC).astimezone(IST).date() + timedelta(days=3)
    service.materialize(
        subscription_id="sub-1", user_id="user-1", product_id="prod-1", quantity=2,
        delivery_date=delivery, correlation_id="c",
    )
    return repo.get_by_subscription_and_date("sub-1", delivery)


def test_list_detail_and_cancel(client, service, repo, wallet_client):
    order = _confirmed(service, repo)

    listed = client.get("/admin/orders?status=CONFIRMED&pageSize=10", headers=_admin())
    assert listed.status_code == 200
    data = listed.json()["data"]
    assert (data["total"], data["items"][0]["orderId"]) == (1, order.id)
    assert data["items"][0]["adminCanCancel"] is True

    detail = client.get(f"/admin/orders/{order.id}", headers=_admin()).json()["data"]
    assert detail["userId"] == "user-1"

    cancelled = client.post(
        f"/admin/orders/{order.id}/cancel", json={"reason": "Customer asked"}, headers=_admin()
    )
    assert cancelled.status_code == 200
    body = cancelled.json()["data"]
    assert (body["status"], body["cancelledBy"], body["cancelledByAdminId"]) == (
        "CANCELLED", "ADMIN", "admin-7"
    )
    assert body["refundState"] == "REFUNDED"


def test_no_admin_identity_is_401_in_the_usual_envelope(client):
    response = client.get("/admin/orders")

    assert response.status_code == 401
    assert response.json()["status"] == "error"
    assert response.json()["data"]["errorCode"] == "UNAUTHENTICATED"


def test_without_the_orders_page_is_403_and_nothing_is_cancelled(client, service, repo):
    order = _confirmed(service, repo)

    listed = client.get("/admin/orders", headers=_admin(pages="inventory"))
    cancel = client.post(
        f"/admin/orders/{order.id}/cancel", json={"reason": "x"},
        headers=_admin(pages="transactions"),
    )

    assert (listed.status_code, cancel.status_code) == (403, 403)
    assert cancel.json()["data"]["errorCode"] == "FORBIDDEN"
    assert repo.get(order.id).status.value == "CONFIRMED"


def test_missing_reason_is_400(client, service, repo):
    order = _confirmed(service, repo)

    response = client.post(f"/admin/orders/{order.id}/cancel", json={}, headers=_admin())

    assert response.status_code == 400
    assert response.json()["data"]["errorCode"] == "VALIDATION_ERROR"

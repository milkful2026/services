"""MA-163 over HTTP: the five offline sale routes, who may call each, status
codes, the customer-facing exclusions and the sweep leaving offline sales
alone. Other services are fakes; the clock is real, so dates are today (IST)."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from domain.cutoff import IST
from domain.offline_sale_service import OfflineSaleService
from domain.sweep_service import SweepService
from handlers import sweep as sweep_handler
from handlers.app import app
from handlers.dependencies import get_offline_sale_service, get_order_service
from tests.unit.domain.test_offline_sale_service import (
    FakeAccounts,
    FakeCatalog,
    FakeDirectory,
    FakeInventory,
    Metrics,
)


@pytest.fixture
def inventory():
    return FakeInventory()


@pytest.fixture
def client(repo, service, inventory):
    offline = OfflineSaleService(
        repo, FakeAccounts(), FakeDirectory(), FakeCatalog(), inventory,
        detail=service.admin_get, metrics=Metrics(),
    )
    get_order_service.cache_clear()
    get_offline_sale_service.cache_clear()
    app.dependency_overrides[get_order_service] = lambda: service
    app.dependency_overrides[get_offline_sale_service] = lambda: offline
    yield TestClient(app)
    app.dependency_overrides.clear()


def _today() -> str:
    return datetime.now(UTC).astimezone(IST).date().isoformat()


def _headers(roles="Ops", pages="orders", key=None):
    headers = {"X-Admin-Id": "adm_ops", "X-Admin-Roles": roles, "X-Admin-Pages": pages}
    if key:
        headers["Idempotency-Key"] = key
    return headers


SUPER = {"roles": "SuperAdmin"}


def _sale(method="CREDIT", reference=None):
    return {
        "customerSub": "cust-b2b",
        "soldByAdminId": "adm_seller",
        "saleDate": _today(),
        "paymentMethod": method,
        "paymentReference": reference,
        "lines": [{"productId": "prod-milk", "quantity": 5, "unitPricePaise": 3000}],
    }


def _record(client, key="key-http-0001", **kw):
    response = client.post("/admin/orders/offline", json=_sale(**kw), headers=_headers(key=key))
    assert response.status_code in (200, 201), response.json()
    return response


def test_record_is_201_and_a_replay_is_200(client, inventory):
    first = _record(client)
    again = _record(client)

    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["data"]["orderId"] == again.json()["data"]["orderId"]
    assert len(inventory.applied) == 1


def test_record_without_idempotency_key_is_400(client):
    response = client.post("/admin/orders/offline", json=_sale(), headers=_headers())
    assert response.status_code == 400
    assert response.json()["data"]["errorCode"] == "VALIDATION_ERROR"


def test_validation_reason_is_in_the_envelope(client):
    body = _sale(method="UPI")
    response = client.post(
        "/admin/orders/offline", json=body, headers=_headers(key="key-http-0002")
    )
    data = response.json()["data"]
    assert (response.status_code, data["errorCode"], data["reason"]) == (
        400, "VALIDATION_ERROR", "REFERENCE_REQUIRED"
    )


def test_short_stock_is_409_with_short_lines(client, inventory):
    inventory.short = [{"productId": "prod-milk", "requested": 5, "available": 1}]
    response = client.post(
        "/admin/orders/offline", json=_sale(), headers=_headers(key="key-http-0003")
    )
    data = response.json()["data"]
    assert (response.status_code, data["errorCode"]) == (409, "INSUFFICIENT_STOCK")
    assert data["shortLines"][0]["available"] == 1


def test_record_needs_the_orders_page(client):
    response = client.post(
        "/admin/orders/offline", json=_sale(), headers=_headers(pages="inventory", key="key-x-0001")
    )
    assert response.status_code == 403


def test_corrections_need_superadmin_but_mark_paid_does_not(client):
    order_id = _record(client).json()["data"]["orderId"]
    reason = {"expectedRevision": 1, "reason": "Entered twice"}

    edit = client.put(f"/admin/orders/{order_id}/offline", json=reason, headers=_headers())
    cancel = client.post(f"/admin/orders/{order_id}/offline/cancel", json=reason, headers=_headers())
    paid = client.post(
        f"/admin/orders/{order_id}/offline/mark-paid",
        json={"expectedRevision": 1, "receivedVia": "CASH", "paidOn": _today()},
        headers=_headers(),
    )
    unpaid = client.post(
        f"/admin/orders/{order_id}/offline/mark-unpaid",
        json={"expectedRevision": 2, "reason": "Cheque bounced"},
        headers=_headers(),
    )

    assert (edit.status_code, cancel.status_code, unpaid.status_code) == (403, 403, 403)
    assert edit.json()["data"]["errorCode"] == "FORBIDDEN"
    assert paid.status_code == 200
    assert paid.json()["data"]["offline"]["paymentStatus"] == "PAID"

    undone = client.post(
        f"/admin/orders/{order_id}/offline/mark-unpaid",
        json={"expectedRevision": 2, "reason": "Cheque bounced"},
        headers=_headers(**SUPER),
    )
    assert undone.status_code == 200
    assert undone.json()["data"]["offline"]["paymentStatus"] == "UNPAID"


def test_superadmin_edits_and_cancels(client, inventory):
    order_id = _record(client).json()["data"]["orderId"]
    edit_body = {
        **_sale(),
        "expectedRevision": 1,
        "reason": "Two more crates",
        "lines": [{"productId": "prod-milk", "quantity": 7, "unitPricePaise": 3000}],
    }

    edited = client.put(f"/admin/orders/{order_id}/offline", json=edit_body, headers=_headers(**SUPER))
    stale = client.put(f"/admin/orders/{order_id}/offline", json=edit_body, headers=_headers(**SUPER))
    cancelled = client.post(
        f"/admin/orders/{order_id}/offline/cancel",
        json={"expectedRevision": 2, "reason": "Entered twice"},
        headers=_headers(**SUPER),
    )

    assert edited.status_code == 200
    assert edited.json()["data"]["amountPaise"] == 21_000
    assert (stale.status_code, stale.json()["data"]["errorCode"]) == (409, "REVISION_CONFLICT")
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "CANCELLED"
    assert [a[2] for a in inventory.applied] == ["SALE", "EDIT", "CANCEL"]


def test_offline_routes_on_a_missing_order_are_404(client):
    response = client.post(
        "/admin/orders/ord_nope/offline/cancel",
        json={"expectedRevision": 1, "reason": "Entered twice"},
        headers=_headers(**SUPER),
    )
    assert response.status_code == 404


def test_list_filters_and_unpaid_total(client):
    _record(client, key="key-http-a001")
    _record(client, key="key-http-a002", method="CASH")

    unpaid = client.get(
        "/admin/orders?source=OFFLINE&paymentStatus=UNPAID&status=CONFIRMED", headers=_headers()
    ).json()["data"]
    excluded = client.get("/admin/orders?excludeSource=OFFLINE", headers=_headers()).json()["data"]

    assert (unpaid["total"], unpaid["totalAmountPaise"]) == (1, 15_000)
    assert excluded["total"] == 0


def test_existing_admin_cancel_refuses_an_offline_sale(client, wallet_client):
    order_id = _record(client).json()["data"]["orderId"]
    response = client.post(
        f"/admin/orders/{order_id}/cancel", json={"reason": "wrong button"}, headers=_headers()
    )
    assert (response.status_code, response.json()["data"]["errorCode"]) == (
        409, "USE_OFFLINE_CANCEL"
    )
    assert wallet_client.refund_calls == []


class _NoMetrics:
    def emit(self, name, **dimensions):
        pass


def test_sweep_never_touches_an_offline_sale(client, repo, service):
    order_id = _record(client).json()["data"]["orderId"]
    before = repo.get(order_id)
    sweep = SweepService(
        repo, service, _NoMetrics(), owner="sweep:test", wallet_client=service._wallet_client,
        charge_deadline_hour_ist=23, subscription_order_stale_seconds=0, max_attempts=3,
        lease_seconds=120, batch_size=50,
    )

    sweep_handler.run_once(service=sweep)

    after = repo.get(order_id)
    assert (after.status, after.sweep_attempts, after.revision) == (
        before.status, before.sweep_attempts, before.revision
    )

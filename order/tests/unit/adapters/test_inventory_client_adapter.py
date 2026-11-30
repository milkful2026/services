"""MA-37 — HttpInventoryClient against Inventory's real wire contract
(inventory/src/handlers/inventory_handler.py + shared error envelope)."""

import json

import pytest
import requests
import responses

from adapters.inventory_client_adapter import HttpInventoryClient
from domain.exceptions import InventoryUnavailableError, StockShortError

_BASE = "http://inventory.test/v1/inventory"


def _client(max_retries=1):
    return HttpInventoryClient("http://inventory.test", 1.0, max_retries, 0.0)


def _reservation(status):
    return {"status": "success", "data": {"reservationId": "r1", "status": status}}


def _error(code, status, **details):
    return {"status": "error", "data": {"errorCode": code, "message": "x", **details}}


@responses.activate
def test_reserve_sends_the_contract_body_and_returns_the_status():
    responses.add(responses.POST, f"{_BASE}/reserve", json=_reservation("RESERVED"), status=200)

    status = _client().reserve("cow-milk", "ord_1", 3, 7200, "corr-1")

    assert status == "RESERVED"
    body = json.loads(responses.calls[0].request.body)
    assert body == {"productId": "cow-milk", "orderId": "ord_1", "quantity": 3, "ttlSeconds": 7200}
    assert responses.calls[0].request.headers["x-request-id"] == "corr-1"


@responses.activate
def test_reserve_insufficient_stock_is_a_definite_short_not_retried():
    responses.add(
        responses.POST,
        f"{_BASE}/reserve",
        json=_error("INSUFFICIENT_STOCK", 409, productId="cow-milk", requested=3, available=1),
        status=409,
    )

    with pytest.raises(StockShortError) as exc_info:
        _client().reserve("cow-milk", "ord_1", 3, 7200)

    assert (exc_info.value.requested, exc_info.value.available) == (3, 1)
    assert len(responses.calls) == 1


@responses.activate
def test_reserve_unknown_product_is_short_with_nothing_available():
    responses.add(
        responses.POST, f"{_BASE}/reserve", json=_error("PRODUCT_NOT_FOUND", 404), status=404
    )

    with pytest.raises(StockShortError) as exc_info:
        _client().reserve("ghost", "ord_1", 2, 7200)

    assert exc_info.value.available == 0


@responses.activate
def test_5xx_is_retried_then_unavailable():
    responses.add(responses.POST, f"{_BASE}/reserve", status=503, json={})

    with pytest.raises(InventoryUnavailableError):
        _client(max_retries=2).reserve("cow-milk", "ord_1", 1, 7200)

    assert len(responses.calls) == 3


@responses.activate
def test_5xx_then_success_recovers():
    responses.add(responses.POST, f"{_BASE}/commit", status=502, json={})
    responses.add(responses.POST, f"{_BASE}/commit", json=_reservation("COMMITTED"), status=200)

    assert _client().commit("cow-milk", "ord_1") == "COMMITTED"


@responses.activate
def test_release_of_an_unknown_reservation_is_none_not_an_error():
    responses.add(
        responses.POST, f"{_BASE}/release", json=_error("RESERVATION_NOT_FOUND", 404), status=404
    )

    assert _client().release("cow-milk", "ord_1") is None


@responses.activate
def test_an_unexpected_4xx_fails_closed_without_retrying():
    responses.add(responses.POST, f"{_BASE}/reserve", json=_error("VALIDATION_ERROR", 400),
                  status=400)

    with pytest.raises(InventoryUnavailableError):
        _client(max_retries=2).reserve("cow-milk", "ord_1", 1, 7200)

    assert len(responses.calls) == 1


@responses.activate
def test_a_transport_error_is_unavailable():
    responses.add(
        responses.POST, f"{_BASE}/release", body=requests.exceptions.ConnectionError("refused")
    )

    with pytest.raises(InventoryUnavailableError):
        _client().release("cow-milk", "ord_1")

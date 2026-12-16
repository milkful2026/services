"""MA-163: how the Inventory client maps MA-164's answers."""

import pytest

import adapters.inventory_client_adapter as inventory_adapter
from adapters.inventory_client_adapter import HttpInventoryClient
from domain.exceptions import DependencyUnavailableError, InsufficientStockError


class _Response:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        return {"status": "error", "data": self._data}


@pytest.fixture
def calls(monkeypatch):
    sent = []
    answers = []

    def fake_request(method, url, json, timeout, headers):
        sent.append((method, url, json))
        return answers.pop(0)

    monkeypatch.setattr(inventory_adapter.requests, "request", fake_request)
    return sent, answers


def _client():
    return HttpInventoryClient("http://inventory.test/", backoff_base_seconds=0)


def test_apply_sends_the_ma164_body(calls):
    sent, answers = calls
    answers.append(_Response(200, {}))

    _client().apply_offline_movement("ord_1", 1, "SALE", "adm", [("p1", -5)])

    assert sent == [(
        "POST",
        "http://inventory.test/v1/inventory/offline-sales/ord_1/revisions/1",
        {"kind": "SALE", "actorAdminId": "adm", "lines": [{"productId": "p1", "delta": -5}]},
    )]


def test_short_stock_is_passed_through(calls):
    _, answers = calls
    answers.append(_Response(409, {"errorCode": "INSUFFICIENT_STOCK", "shortLines": [{"productId": "p1"}]}))

    with pytest.raises(InsufficientStockError) as exc:
        _client().apply_offline_movement("ord_1", 1, "SALE", "adm", [("p1", -5)])
    assert exc.value.details["shortLines"] == [{"productId": "p1"}]


def test_5xx_is_retried_once_with_the_same_body(calls):
    sent, answers = calls
    answers.extend([_Response(503), _Response(200, {})])

    _client().apply_offline_movement("ord_1", 2, "EDIT", "adm", [("p1", 1)])

    assert len(sent) == 2 and sent[0] == sent[1]


def test_still_failing_or_other_4xx_is_dependency_unavailable(calls):
    _, answers = calls
    answers.extend([_Response(500), _Response(500)])
    with pytest.raises(DependencyUnavailableError):
        _client().apply_offline_movement("ord_1", 1, "SALE", "adm", [("p1", -1)])

    answers.append(_Response(409, {"errorCode": "IDEMPOTENCY_CONFLICT"}))
    with pytest.raises(DependencyUnavailableError):
        _client().apply_offline_movement("ord_1", 1, "SALE", "adm", [("p1", -1)])


def test_reverse_is_a_delete_of_that_revision(calls):
    sent, answers = calls
    answers.append(_Response(200, {}))

    _client().reverse_offline_movement("ord_1", 2, "adm")

    assert sent[0][:2] == ("DELETE", "http://inventory.test/v1/inventory/offline-sales/ord_1/revisions/2")

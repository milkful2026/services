import json
from datetime import date

import pytest

import handlers.admin_customers.create_handler as create_handler
from domain.exceptions import CustomerAlreadyExistsError
from domain.models import CustomerAccount


class FakeCreateService:
    def __init__(self, raises=None):
        self.raises = raises
        self.calls = []

    def set_correlation_id(self, correlation_id):
        pass

    def create_customer(self, **kwargs):
        self.calls.append(kwargs)
        if self.raises:
            raise self.raises
        return CustomerAccount(
            id="cust-9", name=kwargs["name"], mobile=kwargs["mobile"], email=kwargs["email"],
            account_type=kwargs["account_type"], status=kwargs["status"],
            status_reason=kwargs["reason"],
            last_status_change_at=None,
        )


@pytest.fixture(autouse=True)
def _reset_deps():
    create_handler._deps = None
    yield
    create_handler._deps = None


def _inject(raises=None):
    service = FakeCreateService(raises=raises)
    create_handler._deps = {"service": service}
    return service


_ADDRESS = {
    "lines": ["Flat 402"], "city": "Pune", "state": "Maharashtra",
    "pincode": "411045", "lat": 18.559, "lng": 73.7868,
}


def _event(body, pages="customer_accounts"):
    return {
        "body": json.dumps(body),
        "headers": {"x-request-id": "corr-1"},
        "requestContext": {
            "authorizer": {"lambda": {"adminId": "admin-1", "roles": "Ops", "pages": pages}}
        },
    }


def test_creates_customer_and_returns_201():
    service = _inject()

    response = create_handler.handler(
        _event({
            "name": "Asha", "mobile": "+919812345678", "address": _ADDRESS,
            "accountType": "B2B", "status": "Suspended", "reason": "Dues", "until": "2026-12-20",
        }),
        None,
    )

    assert response["statusCode"] == 201
    assert json.loads(response["body"])["data"]["id"] == "cust-9"
    [call] = service.calls
    assert call["actor_admin_id"] == "admin-1"
    assert call["account_type"] == "B2B"
    assert call["until"] == date(2026, 12, 20)
    assert call["address"].pincode == "411045" and call["address"].is_default is True


def test_status_defaults_to_active():
    service = _inject()

    create_handler.handler(
        _event({"name": "Asha", "mobile": "+919812345678", "address": _ADDRESS}), None
    )

    assert service.calls[0]["status"] == "Active"
    assert service.calls[0]["account_type"] == "B2C"


def test_without_customers_page_is_403_and_creates_nothing():
    service = _inject()

    response = create_handler.handler(
        _event({"name": "Asha", "mobile": "+919812345678", "address": _ADDRESS}, pages="inventory"),
        None,
    )

    assert response["statusCode"] == 403
    assert service.calls == []


def test_missing_address_is_400():
    _inject()

    response = create_handler.handler(_event({"name": "Asha", "mobile": "+919812345678"}), None)

    assert response["statusCode"] == 400


def test_duplicate_is_409():
    _inject(raises=CustomerAlreadyExistsError("exists"))

    response = create_handler.handler(
        _event({"name": "Asha", "mobile": "+919812345678", "address": _ADDRESS}), None
    )

    assert response["statusCode"] == 409
    assert json.loads(response["body"])["data"]["errorCode"] == "CUSTOMER_ALREADY_EXISTS"

import json

import pytest

import handlers.my_profile.add_address_handler as add_address_handler
import handlers.my_profile.common as common
import handlers.my_profile.delete_address_handler as delete_address_handler
import handlers.my_profile.update_profile_handler as update_profile_handler
from domain.exceptions import DefaultAddressDeleteError, NotServiceableError
from domain.models import Address, UserProfile


def _profile(**overrides) -> UserProfile:
    defaults = dict(
        user_id="u1", name="Priya", mobile="+919876543210", account_type="B2C",
        default_address_id="a1", email="priya@freshoza.in",
        addresses=[Address(id="a1", lines=["12 MG Road"], city="Bangalore", state="Karnataka",
                           pincode="560001", lat=12.97, lng=77.59, is_default=True)],
    )
    defaults.update(overrides)
    return UserProfile(**defaults)


class FakeService:
    def __init__(self, raises=None):
        self.raises = raises
        self.calls: list[tuple] = []

    def set_correlation_id(self, cid):
        pass

    def update_profile(self, sub, name, email, email_set):
        self.calls.append(("update_profile", sub, name, email, email_set))
        return _profile(name=name or "Priya")

    def add_address(self, sub, address, make_default):
        self.calls.append(("add_address", sub, address.pincode, make_default))
        if self.raises:
            raise self.raises
        return _profile()

    def delete_address(self, sub, address_id):
        self.calls.append(("delete_address", sub, address_id))
        if self.raises:
            raise self.raises
        return _profile()


@pytest.fixture
def fake(monkeypatch):
    service = FakeService()
    monkeypatch.setattr(common, "_service", service)
    yield service
    common._service = None


def _event(body=None, sub="sub-1", path_id=None):
    event = {
        "headers": {"x-request-id": "corr-1"},
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": sub}}}} if sub else {},
        "body": json.dumps(body) if body is not None else None,
    }
    if path_id:
        event["pathParameters"] = {"id": path_id}
    return event


def test_update_profile_returns_the_updated_profile(fake):
    response = update_profile_handler.handler(_event({"name": "Priya Sharma"}), None)

    assert response["statusCode"] == 200
    data = json.loads(response["body"])["data"]
    assert data["name"] == "Priya Sharma"
    assert data["email"] == "priya@freshoza.in"
    assert data["addresses"][0]["isDefault"] is True
    # email omitted = left alone
    assert fake.calls == [("update_profile", "sub-1", "Priya Sharma", None, False)]


def test_explicit_null_email_clears_it(fake):
    update_profile_handler.handler(_event({"email": None}), None)

    assert fake.calls == [("update_profile", "sub-1", None, None, True)]


def test_mobile_number_cannot_be_changed(fake):
    response = update_profile_handler.handler(_event({"name": "X Y", "mobile": "+919999999999"}), None)

    assert response["statusCode"] == 400
    assert json.loads(response["body"])["data"]["message"] == "Your mobile number can't be changed"
    assert fake.calls == []


def test_request_without_a_verified_sub_is_rejected(fake):
    response = update_profile_handler.handler(_event({"name": "X Y"}, sub=None), None)

    assert response["statusCode"] == 400
    assert fake.calls == []


def test_add_address_maps_not_serviceable_to_422(monkeypatch):
    service = FakeService(raises=NotServiceableError("no"))
    monkeypatch.setattr(common, "_service", service)
    body = {"lines": ["Flat 4"], "city": "Pune", "state": "MH", "pincode": "411001", "lat": 18.5, "lng": 73.8,
            "makeDefault": True}

    response = add_address_handler.handler(_event(body), None)

    assert response["statusCode"] == 422
    assert json.loads(response["body"])["data"]["errorCode"] == "NOT_SERVICEABLE"
    assert service.calls == [("add_address", "sub-1", "411001", True)]
    common._service = None


def test_deleting_the_default_address_is_409(monkeypatch):
    service = FakeService(raises=DefaultAddressDeleteError("default"))
    monkeypatch.setattr(common, "_service", service)

    response = delete_address_handler.handler(_event(path_id="a1"), None)

    assert response["statusCode"] == 409
    assert json.loads(response["body"])["data"]["errorCode"] == "CANNOT_DELETE_DEFAULT_ADDRESS"
    common._service = None

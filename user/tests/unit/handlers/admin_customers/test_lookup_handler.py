import json

import pytest

import handlers.admin_customers.lookup_handler as lookup_handler
from adapters.user_repository import SqlAlchemyUserRepository
from domain.customer_status_service import CustomerStatusService
from domain.models import Address


class NoCognito:
    def set_correlation_id(self, correlation_id):
        pass


@pytest.fixture
def repository(sqlite_engine):
    repo = SqlAlchemyUserRepository(engine=sqlite_engine)
    for sub, mobile, name in [
        ("sub-1", "+919812345678", "Asha Patil"),
        ("sub-2", "+919800000002", "Rohan Enterprises"),
    ]:
        repo.register(
            cognito_sub=sub, mobile=mobile, name=name, email=None,
            addresses=[Address(lines=["1 Lane"], city="Pune", state="MH", pincode="411045",
                               lat=18.5, lng=73.8, is_default=True)],
            preferred_slot_id=None, consents=[], outbox_event_type="UserRegistered",
            outbox_payload={},
        )
    lookup_handler._deps = {"service": CustomerStatusService(repo, NoCognito())}
    yield repo
    lookup_handler._deps = None


def _event(params, pages="orders"):
    return {
        "headers": {},
        "queryStringParameters": params,
        "requestContext": {
            "authorizer": {"lambda": {"adminId": "a1", "roles": "Ops", "pages": pages}}
        },
    }


def _items(response):
    return json.loads(response["body"])["data"]["items"]


def test_by_subs_skips_unknown_ones(repository):
    response = lookup_handler.handler(_event({"subs": "sub-2,unknown,sub-1,sub-2"}), None)

    assert response["statusCode"] == 200
    assert sorted((i["cognitoSub"], i["name"], i["mobile"]) for i in _items(response)) == [
        ("sub-1", "Asha Patil", "+919812345678"),
        ("sub-2", "Rohan Enterprises", "+919800000002"),
    ]


@pytest.mark.parametrize("mobile", ["9812345678", "+91 98123 45678", "+919812345678"])
def test_by_mobile(repository, mobile):
    response = lookup_handler.handler(_event({"mobile": mobile}, pages="transactions"), None)

    assert [i["cognitoSub"] for i in _items(response)] == ["sub-1"]


def test_unknown_mobile_is_an_empty_list_and_a_bad_one_is_400(repository):
    assert _items(lookup_handler.handler(_event({"mobile": "9000000000"}), None)) == []
    assert lookup_handler.handler(_event({"mobile": "12345"}), None)["statusCode"] == 400


def test_too_many_subs_is_400(repository):
    subs = ",".join(f"s{i}" for i in range(101))

    assert lookup_handler.handler(_event({"subs": subs}), None)["statusCode"] == 400


def test_needs_customers_orders_or_transactions_page(repository):
    assert lookup_handler.handler(_event({"subs": "sub-1"}, pages="customer_accounts"), None)[
        "statusCode"
    ] == 200
    assert lookup_handler.handler(_event({"subs": "sub-1"}, pages="inventory,catalog"), None)[
        "statusCode"
    ] == 403
    no_identity = _event({"subs": "sub-1"})
    del no_identity["requestContext"]
    assert lookup_handler.handler(no_identity, None)["statusCode"] == 401

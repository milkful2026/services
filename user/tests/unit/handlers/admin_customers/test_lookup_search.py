"""MA-165 FR-1/FR-2/FR-3 — customer search for the offline-sale picker,
and the internal account check the Order Service calls."""

import json

import pytest

import handlers.admin_customers.lookup_handler as lookup_handler
import handlers.internal_account_handler as internal_account_handler
from adapters.user_repository import SqlAlchemyUserRepository, users_table
from domain.customer_status_service import CustomerStatusService
from domain.models import Address


class NoCognito:
    def set_correlation_id(self, correlation_id):
        pass


CUSTOMERS = [
    # sub, mobile, name, account type, status
    ("sub-1", "+919800000001", "Sharma Retail", "B2C", "Active"),
    ("sub-2", "+919800000002", "Sharma Dairy Supplies", "B2B", "Active"),
    ("sub-3", "+919800000003", "Sharma Hotels", "B2B", "Suspended"),
    ("sub-4", "+919811112222", "Patel 100%_Foods", "B2B", "Active"),
    ("sub-5", "+919800000005", "Asha Caterers", "B2B", "Active"),
]


@pytest.fixture
def repository(sqlite_engine):
    repo = SqlAlchemyUserRepository(engine=sqlite_engine)
    for sub, mobile, name, account_type, _ in CUSTOMERS:
        repo.register(
            cognito_sub=sub, mobile=mobile, name=name, email=f"{sub}@sharma.example",
            addresses=[Address(lines=["1 Lane"], city="Pune", state="MH", pincode="411045",
                               lat=18.5, lng=73.8, is_default=True)],
            preferred_slot_id=None, consents=[], outbox_event_type="UserRegistered",
            outbox_payload={}, account_type=account_type,
        )
    with sqlite_engine.begin() as conn:
        for sub, _, _, _, status in CUSTOMERS:
            conn.execute(
                users_table.update().where(users_table.c.cognito_sub == sub).values(status=status)
            )
    service = CustomerStatusService(repo, NoCognito())
    lookup_handler._deps = {"service": service}
    internal_account_handler._deps = {"service": service}
    yield repo
    lookup_handler._deps = None
    internal_account_handler._deps = None


def _event(params, pages="orders"):
    return {
        "headers": {},
        "queryStringParameters": params,
        "requestContext": {
            "authorizer": {"lambda": {"adminId": "a1", "roles": "Ops", "pages": pages}}
        },
    }


def _search(params, pages="orders"):
    response = lookup_handler.handler(_event(params, pages), None)
    return response["statusCode"], json.loads(response["body"])["data"]


def test_search_active_b2b_only(repository):
    status, data = _search({"search": "sharma", "accountType": "B2B", "status": "Active"})

    assert status == 200
    assert [(i["name"], i["accountType"], i["status"]) for i in data["items"]] == [
        ("Sharma Dairy Supplies", "B2B", "Active"),
    ]


def test_search_matches_mobile_and_not_email(repository):
    assert [i["cognitoSub"] for i in _search({"search": "11112222"})[1]["items"]] == ["sub-4"]
    # Every customer's email contains "sharma.example"; only names match.
    assert {i["cognitoSub"] for i in _search({"search": "sharma"})[1]["items"]} == {
        "sub-1", "sub-2", "sub-3",
    }


def test_search_results_sorted_by_name_and_limited(repository):
    _, data = _search({"search": "sharma", "limit": "2"})

    assert [i["name"] for i in data["items"]] == ["Sharma Dairy Supplies", "Sharma Hotels"]


def test_percent_and_underscore_match_literally(repository):
    assert [i["cognitoSub"] for i in _search({"search": "100%_"})[1]["items"]] == ["sub-4"]
    assert _search({"search": "%z"})[1]["items"] == []  # % is not a wildcard


@pytest.mark.parametrize(
    "params",
    [
        {"search": "s"},
        {"search": "   "},
        {"search": "x" * 51},
        {"search": "sharma", "accountType": "B2X"},
        {"search": "sharma", "status": "Gone"},
        {"search": "sharma", "limit": "26"},
        {"search": "sharma", "limit": "abc"},
        {"search": "sharma", "subs": "sub-1"},
        {"search": "sharma", "mobile": "9800000001"},
    ],
)
def test_bad_search_is_400(repository, params):
    assert _search(params)[0] == 400


def test_lookup_by_subs_now_includes_account_type(repository):
    _, data = _search({"subs": "sub-2"}, pages="transactions")

    assert data["items"][0]["accountType"] == "B2B"


def test_search_needs_a_lookup_page(repository):
    assert _search({"search": "sharma"}, pages="inventory")[0] == 403


# --- FR-3 internal account check ----------------------------------------------


def _account(sub):
    response = internal_account_handler.handler(
        {"headers": {}, "queryStringParameters": {"cognitoSub": sub} if sub else None}, None
    )
    return response["statusCode"], json.loads(response["body"])["data"]


def test_internal_account_returns_type_and_status(repository):
    assert _account("sub-3") == (
        200,
        {"cognitoSub": "sub-3", "accountType": "B2B", "status": "Suspended",
         "name": "Sharma Hotels"},
    )


def test_internal_account_unknown_is_404_and_missing_is_400(repository):
    assert _account("nobody")[0] == 404
    assert _account(None)[0] == 400
    assert _account("x" * 129)[0] == 400

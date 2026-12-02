import pytest

from handlers.admin_context import (
    CUSTOMER_ACCOUNTS_PAGE,
    AdminAuthenticationError,
    AdminForbiddenError,
    get_caller_admin,
)


def _event(**context):
    return {"requestContext": {"authorizer": {"lambda": context}}}


def test_get_caller_admin_reads_lambda_authorizer_context():
    event = _event(adminId="admin-1", email="a@x.com", roles="Ops,Finance", pages="customer_accounts,inventory")

    caller = get_caller_admin(event)

    assert caller == {
        "adminId": "admin-1",
        "email": "a@x.com",
        "roles": ["Ops", "Finance"],
        "pages": ["customer_accounts", "inventory"],
    }


def test_get_caller_admin_raises_when_context_missing():
    with pytest.raises(AdminAuthenticationError):
        get_caller_admin({})


def test_get_caller_admin_raises_when_admin_id_missing():
    with pytest.raises(AdminAuthenticationError):
        get_caller_admin(_event(roles="Ops", pages="customer_accounts"))


def test_required_page_granted_passes():
    caller = get_caller_admin(
        _event(adminId="admin-1", roles="Ops", pages="customer_accounts"), required_page=CUSTOMER_ACCOUNTS_PAGE
    )
    assert caller["adminId"] == "admin-1"


def test_required_page_missing_is_forbidden():
    with pytest.raises(AdminForbiddenError) as exc_info:
        get_caller_admin(_event(adminId="admin-1", roles="Finance", pages="inventory"), required_page="customer_accounts")
    assert exc_info.value.http_status == 403


def test_admin_with_no_pages_is_forbidden():
    with pytest.raises(AdminForbiddenError):
        get_caller_admin(_event(adminId="admin-1", roles="Finance", pages=""), required_page="customer_accounts")

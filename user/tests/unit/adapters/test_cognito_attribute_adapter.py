"""Cognito attribute adapter tests against moto's cognito-idp mock —
same fidelity caveats as MA-92's test_cognito_adapter.py: these validate
the adapter's boto3 call shape and control flow, not real Cognito
semantics."""

import boto3
import pytest
from botocore.exceptions import ClientError

from adapters.cognito_attribute_adapter import CognitoAttributeAdapter
from domain.exceptions import ExternalServiceUnavailableError


@pytest.fixture
def pool_with_default_pincode_attribute(aws):
    """A pool schema that actually has custom:default_pincode defined —
    i.e. the state MA-92's stack needs to be updated to reach (see this
    adapter module's docstring)."""
    client = boto3.client("cognito-idp", region_name="ap-south-1")
    pool = client.create_user_pool(
        PoolName="milkful-test-pool",
        UsernameAttributes=["phone_number"],
        Schema=[
            {"Name": "phone_number", "AttributeDataType": "String", "Mutable": True},
            {"Name": "default_pincode", "AttributeDataType": "String", "Mutable": True},
        ],
    )
    pool_id = pool["UserPool"]["Id"]
    return {"client": client, "pool_id": pool_id}


def test_sync_profile_attributes_updates_existing_user(pool_with_default_pincode_attribute):
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919876543210",
        UserAttributes=[{"Name": "phone_number", "Value": "+919876543210"}],
        MessageAction="SUPPRESS",
    )
    user_attrs = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")[
        "UserAttributes"
    ]
    cognito_sub = next(a["Value"] for a in user_attrs if a["Name"] == "sub")

    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")
    adapter.sync_profile_attributes(cognito_sub, "Priya Sharma", "560001")

    updated_attrs = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")[
        "UserAttributes"
    ]
    values = {a["Name"]: a["Value"] for a in updated_attrs}
    assert values["name"] == "Priya Sharma"
    assert values["custom:default_pincode"] == "560001"


_FAKE_UUID_SUB = "11111111-2222-3333-4444-555555555555"


def test_get_mobile_by_sub_returns_the_phone_number_attribute_not_username(
    pool_with_default_pincode_attribute,
):
    """Real end-to-end coverage, no stubbing: moto correctly models real
    AWS Cognito's documented UsernameAttributes behavior (confirmed by
    reading moto.cognitoidp.models.CognitoIdpBackend.admin_create_user's
    own source) — Username always becomes an internally-assigned GUID,
    never the value passed in, and that value instead lands in the
    `phone_number` attribute. get_mobile_by_sub must read that attribute,
    not Username — see test_username_is_never_the_supplied_value below
    for the same fact demonstrated directly against admin_get_user."""
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919876543210",
        UserAttributes=[{"Name": "phone_number", "Value": "+919876543210"}],
        MessageAction="SUPPRESS",
    )
    user_attrs = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")[
        "UserAttributes"
    ]
    cognito_sub = next(a["Value"] for a in user_attrs if a["Name"] == "sub")

    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")

    assert adapter.get_mobile_by_sub(cognito_sub) == "+919876543210"


def test_username_is_never_the_supplied_value(pool_with_default_pincode_attribute):
    """Real AWS Cognito, with UsernameAttributes=["phone_number"] (this
    pool's actual config — see identity-auth's cognito_adapter.py),
    always assigns a persistent internal GUID as Username (reused as
    `sub`) and stores the supplied value in the `phone_number` attribute
    instead — never Username itself. moto deliberately mirrors this (see
    its own source comment on admin_create_user); this was previously
    misread as a moto fidelity gap, which led get_mobile_by_sub to read
    Username instead of the phone_number attribute — a bug that would
    have reproduced against real AWS too, not just under moto."""
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919876543210",
        UserAttributes=[{"Name": "phone_number", "Value": "+919876543210"}],
        MessageAction="SUPPRESS",
    )

    user = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")

    assert user["Username"] != "+919876543210"


def test_get_mobile_by_sub_returns_none_for_no_matching_user(pool_with_default_pincode_attribute):
    adapter = CognitoAttributeAdapter(
        user_pool_id=pool_with_default_pincode_attribute["pool_id"], region_name="ap-south-1"
    )

    assert adapter.get_mobile_by_sub(_FAKE_UUID_SUB) is None


def test_sync_profile_attributes_no_matching_user_is_a_noop(pool_with_default_pincode_attribute):
    adapter = CognitoAttributeAdapter(
        user_pool_id=pool_with_default_pincode_attribute["pool_id"], region_name="ap-south-1"
    )

    adapter.sync_profile_attributes(_FAKE_UUID_SUB, "Priya Sharma", "560001")  # must not raise


def test_sync_profile_attributes_wraps_list_users_client_error(
    pool_with_default_pincode_attribute, monkeypatch
):
    adapter = CognitoAttributeAdapter(
        user_pool_id=pool_with_default_pincode_attribute["pool_id"], region_name="ap-south-1"
    )

    def _raise(*args, **kwargs):
        raise ClientError({"Error": {"Code": "InternalErrorException"}}, "ListUsers")

    monkeypatch.setattr(adapter._client, "list_users", _raise)

    with pytest.raises(ExternalServiceUnavailableError):
        adapter.sync_profile_attributes(_FAKE_UUID_SUB, "Priya", "560001")


def test_sync_profile_attributes_rejects_non_uuid_sub_without_querying_cognito(
    pool_with_default_pincode_attribute, monkeypatch
):
    # A sub that could break out of the ListUsers Filter string (or is
    # otherwise not the UUID shape Cognito always assigns) must be
    # rejected outright, not interpolated into the filter.
    adapter = CognitoAttributeAdapter(
        user_pool_id=pool_with_default_pincode_attribute["pool_id"], region_name="ap-south-1"
    )

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("list_users must not be called for a non-UUID sub")

    monkeypatch.setattr(adapter._client, "list_users", _fail_if_called)

    with pytest.raises(ExternalServiceUnavailableError):
        adapter.sync_profile_attributes('sub" OR "1"="1', "Priya", "560001")


def test_moto_does_not_enforce_schema_for_undefined_custom_attributes(cognito_user_pool):
    """Documents a moto fidelity gap discovered while writing this test:
    moto's admin_update_user_attributes does NOT reject writes to a
    custom attribute absent from the pool's schema, unlike real Cognito.
    This test intentionally asserts moto's (lenient) behavior rather than
    the real-AWS behavior it can't emulate — the cross-stack gap this
    module's docstring flags (MA-92's actual pool has no
    custom:default_pincode attribute) is real, but moto can't be used to
    demonstrate it failing; that needs a human against real/LocalStack
    Cognito.
    """
    client = cognito_user_pool["client"]
    pool_id = cognito_user_pool["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919876543210",
        UserAttributes=[{"Name": "phone_number", "Value": "+919876543210"}],
        MessageAction="SUPPRESS",
    )
    user_attrs = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")[
        "UserAttributes"
    ]
    cognito_sub = next(a["Value"] for a in user_attrs if a["Name"] == "sub")

    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")

    adapter.sync_profile_attributes(cognito_sub, "Priya Sharma", "560001")  # moto allows this


# --- MA-139: disable_user / enable_user ---


def test_disable_user_calls_admin_disable_user(pool_with_default_pincode_attribute):
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919876543210",
        UserAttributes=[{"Name": "phone_number", "Value": "+919876543210"}],
        MessageAction="SUPPRESS",
    )
    user_attrs = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")[
        "UserAttributes"
    ]
    cognito_sub = next(a["Value"] for a in user_attrs if a["Name"] == "sub")

    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")
    adapter.disable_user(cognito_sub)

    user = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")
    assert user["Enabled"] is False


def test_enable_user_calls_admin_enable_user(pool_with_default_pincode_attribute):
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919876543210",
        UserAttributes=[{"Name": "phone_number", "Value": "+919876543210"}],
        MessageAction="SUPPRESS",
    )
    user_attrs = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")[
        "UserAttributes"
    ]
    cognito_sub = next(a["Value"] for a in user_attrs if a["Name"] == "sub")
    client.admin_disable_user(UserPoolId=pool_id, Username="+919876543210")

    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")
    adapter.enable_user(cognito_sub)

    user = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")
    assert user["Enabled"] is True


def test_disable_user_raises_when_no_matching_cognito_user(pool_with_default_pincode_attribute):
    """Spec section 9's orphaned-Cognito-state edge case — a cognito_sub
    with no matching Cognito user must surface as a retryable error, never
    be silently swallowed the way sync_profile_attributes's own no-op
    behavior is for that same "user not found" case."""
    adapter = CognitoAttributeAdapter(
        user_pool_id=pool_with_default_pincode_attribute["pool_id"], region_name="ap-south-1"
    )
    with pytest.raises(ExternalServiceUnavailableError):
        adapter.disable_user(_FAKE_UUID_SUB)


def test_enable_user_raises_when_no_matching_cognito_user(pool_with_default_pincode_attribute):
    adapter = CognitoAttributeAdapter(
        user_pool_id=pool_with_default_pincode_attribute["pool_id"], region_name="ap-south-1"
    )
    with pytest.raises(ExternalServiceUnavailableError):
        adapter.enable_user(_FAKE_UUID_SUB)


def test_disable_user_wraps_admin_disable_user_client_error(
    pool_with_default_pincode_attribute, monkeypatch
):
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919876543210",
        UserAttributes=[{"Name": "phone_number", "Value": "+919876543210"}],
        MessageAction="SUPPRESS",
    )
    user_attrs = client.admin_get_user(UserPoolId=pool_id, Username="+919876543210")[
        "UserAttributes"
    ]
    cognito_sub = next(a["Value"] for a in user_attrs if a["Name"] == "sub")

    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")

    def _raise(*args, **kwargs):
        raise ClientError({"Error": {"Code": "InternalErrorException"}}, "AdminDisableUser")

    monkeypatch.setattr(adapter._client, "admin_disable_user", _raise)

    with pytest.raises(ExternalServiceUnavailableError):
        adapter.disable_user(cognito_sub)


def test_find_or_create_user_by_mobile_creates_a_verified_phone_login(
    pool_with_default_pincode_attribute,
):
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")

    login = adapter.find_or_create_user_by_mobile("+919812345678")

    attrs = {
        a["Name"]: a["Value"]
        for a in client.admin_get_user(UserPoolId=pool_id, Username="+919812345678")[
            "UserAttributes"
        ]
    }
    assert (login.sub, login.created, login.enabled) == (attrs["sub"], True, True)
    assert attrs["phone_number"] == "+919812345678"
    assert attrs["phone_number_verified"] == "true"


def test_find_or_create_user_by_mobile_reuses_an_existing_login_and_reverifies_it(
    pool_with_default_pincode_attribute,
):
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    client.admin_create_user(
        UserPoolId=pool_id,
        Username="+919812345678",
        UserAttributes=[
            {"Name": "phone_number", "Value": "+919812345678"},
            {"Name": "phone_number_verified", "Value": "false"},
        ],
        MessageAction="SUPPRESS",
    )
    client.admin_disable_user(UserPoolId=pool_id, Username="+919812345678")
    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")

    login = adapter.find_or_create_user_by_mobile("+919812345678")

    assert (login.created, login.enabled) == (False, False)
    user = client.admin_get_user(UserPoolId=pool_id, Username="+919812345678")
    attrs = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
    assert attrs["phone_number_verified"] == "true"  # identity-auth's OTP sign-in needs this
    assert len(client.list_users(UserPoolId=pool_id)["Users"]) == 1


def test_find_or_create_user_by_mobile_reuses_a_login_created_concurrently(
    pool_with_default_pincode_attribute,
):
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")
    first = adapter.find_or_create_user_by_mobile("+919812345678")
    # The other request's lookup ran before this login existed.
    real_get = adapter._get_user_by_mobile
    lookups = iter([None])
    adapter._get_user_by_mobile = lambda mobile: next(lookups, None) or real_get(mobile)

    second = adapter.find_or_create_user_by_mobile("+919812345678")

    assert (second.sub, second.created) == (first.sub, False)


def test_delete_user_by_mobile_removes_the_login(pool_with_default_pincode_attribute):
    client = pool_with_default_pincode_attribute["client"]
    pool_id = pool_with_default_pincode_attribute["pool_id"]
    adapter = CognitoAttributeAdapter(user_pool_id=pool_id, region_name="ap-south-1")
    adapter.find_or_create_user_by_mobile("+919812345678")

    adapter.delete_user_by_mobile("+919812345678")
    adapter.delete_user_by_mobile("+919812345678")  # already gone: logged, not raised

    assert client.list_users(UserPoolId=pool_id)["Users"] == []

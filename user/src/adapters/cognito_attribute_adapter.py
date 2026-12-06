"""User Service's own narrow, single-purpose Cognito adapter —
services/README.md §3.7's "only place" restriction is per-service, not
repo-wide (same note as MA-92's cognito_adapter.py). Two responsibilities:

1. `sync_profile_attributes` — AdminUpdateUserAttributes for `name` /
   `custom:default_pincode` (spec §4 FR-1 step 4).
2. `get_mobile_by_sub` — resolves the registering user's mobile number
   server-side via Cognito, since the spec authorizes `/users/register`
   with a Cognito *access* token (§FR-1: "Bearer JWT (Cognito access
   token)"), and access tokens never carry profile attributes like
   `phone_number` — only ID tokens do. Deriving mobile from a
   `phone_number` JWT claim (the original implementation) was a latent
   bug that couldn't work against a real access token; this fixes it
   without touching identity-auth's already-reviewed response contract.

Both are keyed by `sub` (a real, filterable standard ListUsers attribute
— unlike custom attributes, see MA-92's cognito_adapter.py for that
distinction) since this service only has the JWT's `sub` claim.

`Username` is NOT the mobile number, despite this pool having
UsernameAttributes=[phone_number]. Confirmed against real AWS Cognito's
documented behavior (and moto, which deliberately mirrors it — see
moto.cognitoidp.models.CognitoIdpBackend.admin_create_user's own
comment): when UsernameAttributes includes phone_number, Cognito stores
the supplied value in the `phone_number` attribute but always assigns a
separate, persistent GUID as the actual `Username` (the same GUID also
returned as `sub`). So `get_mobile_by_sub` must read the `phone_number`
attribute out of ListUsers' `Attributes`, never `Username` — an earlier
version of this adapter conflated the two, which worked against nothing
but a mistaken assumption and would silently write Cognito's GUID into
`users.mobile` (VARCHAR(20)) in any real deployment, not just under
moto. `sync_profile_attributes` still needs the real `Username` (the
GUID) to identify the user in AdminUpdateUserAttributes — that part was
already correct and is unchanged.

**Cross-stack schema dependency, flagged not fixed here**:
`custom:default_pincode` must exist in the Cognito User Pool's schema —
custom attributes can only be added at pool *creation*, never after. That
pool is provisioned by MA-92's `identity_auth_stack.py`, which does not
currently define this attribute. This adapter is correct against the
*intended* schema, but will fail in a real deployment until MA-92's stack
is updated — a cross-PR follow-up for a human, not something this PR can
or should silently patch into someone else's already-merged stack.
"""

import logging
import re

import boto3
from botocore.exceptions import ClientError

from adapters.retry import call_with_retry
from domain.exceptions import ExternalServiceUnavailableError
from domain.models import CognitoLogin

logger = logging.getLogger(__name__)

# Cognito's own `sub` is always a UUID it assigns itself (even for
# federated users — the upstream IdP's subject claim is never used as
# Cognito's sub). Enforcing that shape here means a value that could
# break out of the ListUsers Filter string below is rejected outright,
# rather than attempting to escape an underspecified filter grammar.
_SUB_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class CognitoAttributeAdapter:
    def __init__(
        self,
        user_pool_id: str,
        region_name: str,
        correlation_id: str = "",
        max_retries: int = 2,
        backoff_base_seconds: float = 0.2,
    ) -> None:
        self._client = boto3.client("cognito-idp", region_name=region_name)
        self._user_pool_id = user_pool_id
        self._correlation_id = correlation_id
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds

    def set_correlation_id(self, correlation_id: str) -> None:
        self._correlation_id = correlation_id

    def get_mobile_by_sub(self, cognito_sub: str) -> str | None:
        user = self._find_user_by_sub(cognito_sub)
        if user is None:
            return None
        for attr in user.get("Attributes", []):
            if attr.get("Name") == "phone_number":
                return attr.get("Value")
        logger.error(
            "cognito_attribute_adapter: user found for sub but has no phone_number attribute",
            extra={"correlationId": self._correlation_id, "cognitoSub": cognito_sub},
        )
        return None

    def sync_profile_attributes(self, cognito_sub: str, name: str, default_pincode: str) -> None:
        user = self._find_user_by_sub(cognito_sub)
        if user is None:
            return
        username = user["Username"]

        def _on_attempt_failure(exc: Exception, attempt: int) -> None:
            logger.error(
                "cognito_attribute_adapter request failed, retrying",
                extra={
                    "correlationId": self._correlation_id,
                    "attempt": attempt,
                    "error": str(exc),
                },
            )

        try:
            call_with_retry(
                lambda: self._client.admin_update_user_attributes(
                    UserPoolId=self._user_pool_id,
                    Username=username,
                    UserAttributes=[
                        {"Name": "name", "Value": name},
                        {"Name": "custom:default_pincode", "Value": default_pincode},
                    ],
                ),
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(ClientError,),
                on_attempt_failure=_on_attempt_failure,
            )
        except ClientError as exc:
            raise self._wrap("admin_update_user_attributes", exc) from exc

    def disable_user(self, cognito_sub: str) -> None:
        """MA-139 §4 FR-3/FR-4 — `AdminDisableUser` on the consumer pool,
        keyed by `sub` (same lookup path as sync_profile_attributes). A
        `cognito_sub` with no matching Cognito user (spec §9's edge case
        — e.g. manual console deletion) surfaces as a retryable
        ExternalServiceUnavailableError, never silently swallowed."""
        user = self._find_user_by_sub(cognito_sub)
        if user is None:
            raise ExternalServiceUnavailableError(
                "No Cognito user found for this account's sub"
            )
        username = user["Username"]

        def _on_attempt_failure(exc: Exception, attempt: int) -> None:
            logger.error(
                "cognito_attribute_adapter request failed, retrying",
                extra={
                    "correlationId": self._correlation_id,
                    "attempt": attempt,
                    "error": str(exc),
                },
            )

        try:
            call_with_retry(
                lambda: self._client.admin_disable_user(
                    UserPoolId=self._user_pool_id, Username=username
                ),
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(ClientError,),
                on_attempt_failure=_on_attempt_failure,
            )
        except ClientError as exc:
            raise self._wrap("admin_disable_user", exc) from exc

    def enable_user(self, cognito_sub: str) -> None:
        """MA-139 §4 FR-5/FR-7 — `AdminEnableUser` on the consumer pool."""
        user = self._find_user_by_sub(cognito_sub)
        if user is None:
            raise ExternalServiceUnavailableError(
                "No Cognito user found for this account's sub"
            )
        username = user["Username"]

        def _on_attempt_failure(exc: Exception, attempt: int) -> None:
            logger.error(
                "cognito_attribute_adapter request failed, retrying",
                extra={
                    "correlationId": self._correlation_id,
                    "attempt": attempt,
                    "error": str(exc),
                },
            )

        try:
            call_with_retry(
                lambda: self._client.admin_enable_user(
                    UserPoolId=self._user_pool_id, Username=username
                ),
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(ClientError,),
                on_attempt_failure=_on_attempt_failure,
            )
        except ClientError as exc:
            raise self._wrap("admin_enable_user", exc) from exc

    def find_or_create_user_by_mobile(self, mobile: str) -> CognitoLogin:
        """Admin "add customer": the consumer-pool login for `mobile`, made
        the same way identity-auth's OTP sign-up makes it (phone number as
        the username, already verified, no welcome message), so the customer
        can later sign in to the app with an OTP. An existing login for the
        number (someone who started signing up but never finished) is
        reused, and its phone number marked verified again exactly as
        identity-auth does when it reuses one (its sign-in only matches
        verified numbers)."""
        existing = self._get_user_by_mobile(mobile)
        if existing is None:
            try:
                self._client.admin_create_user(
                    UserPoolId=self._user_pool_id,
                    Username=mobile,
                    UserAttributes=[
                        {"Name": "phone_number", "Value": mobile},
                        {"Name": "phone_number_verified", "Value": "true"},
                    ],
                    MessageAction="SUPPRESS",
                )
            except (
                self._client.exceptions.UsernameExistsException,
                self._client.exceptions.AliasExistsException,
            ):
                # Another request created it a moment ago: reuse that one.
                existing = self._get_user_by_mobile(mobile)
                if existing is None:
                    raise ExternalServiceUnavailableError(
                        "Cognito login exists but could not be read"
                    ) from None
            except ClientError as exc:
                raise self._wrap("admin_create_user", exc) from exc
            else:
                created = self._get_user_by_mobile(mobile)
                if created is None:
                    raise ExternalServiceUnavailableError("Created Cognito login could not be read")
                return CognitoLogin(
                    sub=_attr(created.get("UserAttributes", []), "sub"),
                    created=True,
                    enabled=bool(created.get("Enabled", True)),
                )

        attrs = existing.get("UserAttributes", [])
        verified = any(
            a.get("Name") == "phone_number_verified" and a.get("Value") == "true" for a in attrs
        )
        if not verified:
            try:
                self._client.admin_update_user_attributes(
                    UserPoolId=self._user_pool_id,
                    Username=mobile,
                    UserAttributes=[{"Name": "phone_number_verified", "Value": "true"}],
                )
            except ClientError as exc:
                raise self._wrap("admin_update_user_attributes", exc) from exc
        return CognitoLogin(
            sub=_attr(attrs, "sub"), created=False, enabled=bool(existing.get("Enabled", True))
        )

    def delete_user_by_mobile(self, mobile: str) -> None:
        """Removes a login made by find_or_create_user_by_mobile when the
        add didn't go through, so the number isn't left with a login and no
        customer. Best effort: failures are logged, never raised."""
        try:
            self._client.admin_delete_user(UserPoolId=self._user_pool_id, Username=mobile)
        except ClientError as exc:
            logger.error(
                "cognito_attribute_adapter: could not remove an unused login",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )

    def _get_user_by_mobile(self, mobile: str) -> dict | None:
        try:
            return self._client.admin_get_user(UserPoolId=self._user_pool_id, Username=mobile)
        except self._client.exceptions.UserNotFoundException:
            return None
        except ClientError as exc:
            raise self._wrap("admin_get_user", exc) from exc

    def _find_user_by_sub(self, cognito_sub: str) -> dict | None:
        if not _SUB_PATTERN.match(cognito_sub):
            logger.error(
                "cognito_attribute_adapter: cognito_sub is not UUID-shaped, refusing to filter",
                extra={"correlationId": self._correlation_id},
            )
            raise ExternalServiceUnavailableError("Cognito sub has an unexpected shape")

        def _on_attempt_failure(exc: Exception, attempt: int) -> None:
            logger.error(
                "cognito_attribute_adapter request failed, retrying",
                extra={
                    "correlationId": self._correlation_id,
                    "attempt": attempt,
                    "error": str(exc),
                },
            )

        try:
            response = call_with_retry(
                lambda: self._client.list_users(
                    UserPoolId=self._user_pool_id, Filter=f'sub = "{cognito_sub}"', Limit=1
                ),
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(ClientError,),
                on_attempt_failure=_on_attempt_failure,
            )
        except ClientError as exc:
            raise self._wrap("list_users", exc) from exc

        users = response.get("Users", [])
        if not users:
            logger.error(
                "cognito_attribute_adapter: no Cognito user found for sub",
                extra={"correlationId": self._correlation_id, "cognitoSub": cognito_sub},
            )
            return None
        return users[0]

    def _wrap(self, operation: str, exc: ClientError) -> ExternalServiceUnavailableError:
        logger.error(
            f"cognito_attribute_adapter.{operation} failed",
            extra={"correlationId": self._correlation_id, "error": str(exc)},
        )
        return ExternalServiceUnavailableError(f"Cognito {operation} failed")


def _attr(attributes: list[dict], name: str) -> str:
    for attr in attributes:
        if attr.get("Name") == name:
            return attr["Value"]
    raise ExternalServiceUnavailableError(f"Cognito user has no {name} attribute")

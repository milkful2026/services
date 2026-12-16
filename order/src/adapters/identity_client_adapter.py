"""HTTP client for Identity-auth's internal admin directory (MA-165 FR-4):
`GET /v1/internal/admin-directory?ids=a,b` → `{items:[{id,name,status}]}`.

SigV4-signed, like User's internal routes: the route has an
`HttpIamAuthorizer`, and this service's role is granted to call it."""

import logging

import requests
from requests.exceptions import RequestException
from shared.adapters.retry import call_with_retry
from shared.adapters.sigv4 import sign_get_request

from domain.exceptions import DependencyUnavailableError

logger = logging.getLogger(__name__)


class _RetryableIdentityError(Exception):
    pass


class HttpIdentityClient:
    def __init__(
        self,
        base_url: str,
        region_name: str,
        timeout_seconds: float = 2.0,
        max_retries: int = 1,
        backoff_base_seconds: float = 0.2,
        correlation_id: str = "",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._region_name = region_name
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds
        self._correlation_id = correlation_id

    def admin_statuses(self, admin_ids: list[str]) -> dict[str, str]:
        """{admin id: status} for the ids that exist; unknown ids are absent."""
        url = f"{self._base_url}/v1/internal/admin-directory"
        params = {"ids": ",".join(admin_ids)}

        def _attempt() -> dict[str, str]:
            try:
                auth_headers = sign_get_request(url, params, self._region_name)
            except Exception as exc:
                raise _RetryableIdentityError(f"failed to sign request: {exc}") from exc
            try:
                response = requests.get(
                    url,
                    params=params,
                    timeout=self._timeout_seconds,
                    headers={**auth_headers, "x-request-id": self._correlation_id},
                )
            except RequestException as exc:
                raise _RetryableIdentityError(str(exc)) from exc
            if response.status_code != 200:
                raise _RetryableIdentityError(f"Identity-auth returned HTTP {response.status_code}")
            try:
                items = response.json()["data"]["items"]
                return {i["id"]: i["status"] for i in items}
            except (ValueError, KeyError, TypeError) as exc:
                raise _RetryableIdentityError(f"malformed Identity-auth body: {exc}") from exc

        try:
            return call_with_retry(
                _attempt,
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(_RetryableIdentityError,),
                on_attempt_failure=lambda exc, attempt: logger.error(
                    "identity_client.admin_statuses failed",
                    extra={"correlationId": self._correlation_id, "attempt": attempt, "error": str(exc)},
                ),
            )
        except _RetryableIdentityError as exc:
            raise DependencyUnavailableError(
                "Identity-auth is unavailable", {"dependency": "identity-auth"}
            ) from exc

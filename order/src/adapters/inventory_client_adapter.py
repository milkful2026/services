"""HTTP client for Inventory Service's stock reservation routes (MA-118
FR-2..FR-4), used by checkout behind the MA-37 feature flag:

    POST /v1/inventory/reserve   {productId, orderId, quantity, ttlSeconds}
    POST /v1/inventory/commit    {productId, orderId}
    POST /v1/inventory/release   {productId, orderId}

Every call is idempotent on (productId, orderId) in Inventory, so a retry
here — or a resumed checkout repeating a reserve — never double-reserves.
Plain internal HTTP, no auth, same as this service's Wallet/Cart clients
(Inventory's own module docstring: network-level enforcement).

Outcomes:
- reserve: the reservation's status (RESERVED / COMMITTED / RELEASED — an
  idempotent replay returns whatever the key already resolved to), or
  `StockShortError` for a definite "not enough" (409 INSUFFICIENT_STOCK,
  or 404 PRODUCT_NOT_FOUND: Inventory has no stock row, so nothing to sell).
- commit/release: the status, or None when Inventory holds no reservation
  for the key (404 RESERVATION_NOT_FOUND) — nothing to do.
- transport errors and 5xx are retried, then `InventoryUnavailableError`.
"""

import logging

import requests
from requests.exceptions import RequestException
from shared.adapters.retry import call_with_retry

from domain.exceptions import InventoryUnavailableError, StockShortError

logger = logging.getLogger(__name__)


class _RetryableInventoryError(Exception):
    pass


class HttpInventoryClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 3.0,
        max_retries: int = 2,
        backoff_base_seconds: float = 0.2,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds

    def reserve(
        self,
        product_id: str,
        order_id: str,
        quantity: int,
        ttl_seconds: int,
        correlation_id: str = "",
    ) -> str:
        body = {
            "productId": product_id,
            "orderId": order_id,
            "quantity": quantity,
            "ttlSeconds": ttl_seconds,
        }
        status = self._post("reserve", body, correlation_id, product_id, quantity)
        if status is None:  # 404 PRODUCT_NOT_FOUND: no stock row at all
            raise StockShortError(product_id, requested=quantity, available=0)
        return status

    def commit(self, product_id: str, order_id: str, correlation_id: str = "") -> str | None:
        return self._post("commit", {"productId": product_id, "orderId": order_id}, correlation_id)

    def release(self, product_id: str, order_id: str, correlation_id: str = "") -> str | None:
        return self._post("release", {"productId": product_id, "orderId": order_id}, correlation_id)

    def _post(
        self,
        action: str,
        body: dict,
        correlation_id: str,
        product_id: str | None = None,
        quantity: int | None = None,
    ) -> str | None:
        url = f"{self._base_url}/v1/inventory/{action}"

        def _attempt() -> str | None:
            try:
                response = requests.post(
                    url,
                    json=body,
                    timeout=self._timeout_seconds,
                    headers={"x-request-id": correlation_id},
                )
            except RequestException as exc:
                raise _RetryableInventoryError(str(exc)) from exc

            if response.status_code == 200:
                try:
                    return str(response.json()["data"]["status"])
                except (ValueError, KeyError, TypeError) as exc:
                    raise _RetryableInventoryError(f"malformed 200 from Inventory: {exc}") from exc
            code = _error_code(response)
            if response.status_code == 409 and code == "INSUFFICIENT_STOCK":
                data = _error_data(response)
                raise StockShortError(
                    product_id or body["productId"],
                    requested=int(data.get("requested", quantity or 0)),
                    available=int(data.get("available", 0)),
                )
            not_found = ("PRODUCT_NOT_FOUND", "RESERVATION_NOT_FOUND")
            if response.status_code == 404 and code in not_found:
                return None
            if response.status_code >= 500:
                raise _RetryableInventoryError(f"Inventory returned HTTP {response.status_code}")
            # Any other 4xx is a contract bug, not a transient blip —
            # surfaced as unavailable (fail closed) without retrying.
            raise InventoryUnavailableError(
                f"Inventory refused {action} with HTTP {response.status_code} {code}",
                {"action": action, "httpStatus": response.status_code, "errorCode": code},
            )

        def _on_attempt_failure(exc: Exception, attempt: int) -> None:
            logger.warning(
                "inventory_client.attempt_failed",
                extra={"action": action, "attempt": attempt, "error": str(exc)},
            )

        try:
            return call_with_retry(
                _attempt,
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(_RetryableInventoryError,),
                on_attempt_failure=_on_attempt_failure,
            )
        except _RetryableInventoryError as exc:
            raise InventoryUnavailableError(
                f"Inventory {action} unavailable", {"action": action}
            ) from exc


def _error_data(response) -> dict:
    try:
        data = response.json().get("data")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_code(response) -> str | None:
    return _error_data(response).get("errorCode")

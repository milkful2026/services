"""HTTP client for Inventory's offline sale movements (MA-164):
`POST|DELETE /v1/inventory/offline-sales/{orderRef}/revisions/{n}`.

Inventory's internal routes are on its internal load balancer only (never
on API Gateway), so the call is unsigned, like Pricing and Wallet.

A retry sends the identical body, which Inventory answers as a replay if the
first attempt landed (MA-163 §8: 3 s timeout, one retry)."""

import logging

import requests
from requests.exceptions import RequestException
from shared.adapters.retry import call_with_retry

from domain.exceptions import DependencyUnavailableError, InsufficientStockError

logger = logging.getLogger(__name__)


class _RetryableInventoryError(Exception):
    pass


class HttpInventoryClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 3.0,
        max_retries: int = 1,
        backoff_base_seconds: float = 0.2,
        correlation_id: str = "",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds
        self._correlation_id = correlation_id

    def _url(self, order_ref: str, revision: int) -> str:
        return f"{self._base_url}/v1/inventory/offline-sales/{order_ref}/revisions/{revision}"

    def apply_offline_movement(
        self,
        order_ref: str,
        revision: int,
        kind: str,
        actor_admin_id: str,
        lines: list[tuple[str, int]],
    ) -> None:
        """Moves stock by each (product_id, delta): negative takes out,
        positive returns. Raises InsufficientStockError when short."""
        body = {
            "kind": kind,
            "actorAdminId": actor_admin_id,
            "lines": [{"productId": p, "delta": d} for p, d in lines],
        }
        self._send("POST", order_ref, revision, body, "apply")

    def reverse_offline_movement(self, order_ref: str, revision: int, actor_admin_id: str) -> None:
        """Undoes one revision (compensation). Idempotent on Inventory's side."""
        self._send("DELETE", order_ref, revision, {"actorAdminId": actor_admin_id}, "reverse")

    def _send(self, method: str, order_ref: str, revision: int, body: dict, op: str) -> None:
        url = self._url(order_ref, revision)

        def _attempt() -> None:
            try:
                response = requests.request(
                    method,
                    url,
                    json=body,
                    timeout=self._timeout_seconds,
                    headers={"x-request-id": self._correlation_id},
                )
            except RequestException as exc:
                raise _RetryableInventoryError(str(exc)) from exc
            if response.status_code == 200:
                return
            if response.status_code >= 500:
                raise _RetryableInventoryError(f"Inventory returned HTTP {response.status_code}")
            data = _error_data(response)
            if response.status_code == 409 and data.get("errorCode") == "INSUFFICIENT_STOCK":
                raise InsufficientStockError(
                    "Not enough stock for one or more products",
                    {"shortLines": data.get("shortLines", [])},
                )
            # Any other 4xx is a contract mismatch, not something the admin
            # can fix: logged, and answered as the dependency being unusable.
            logger.error(
                "inventory_client.%s rejected",
                op,
                extra={
                    "correlationId": self._correlation_id,
                    "orderRef": order_ref,
                    "revision": revision,
                    "status": response.status_code,
                    "errorCode": data.get("errorCode"),
                    "reason": data.get("reason"),
                },
            )
            raise DependencyUnavailableError(
                "Inventory rejected the stock movement",
                {"dependency": "inventory", "cause": data.get("errorCode")},
            )

        def _on_attempt_failure(exc: Exception, attempt: int) -> None:
            logger.error(
                "inventory_client.%s request failed",
                op,
                extra={"correlationId": self._correlation_id, "attempt": attempt, "error": str(exc)},
            )

        try:
            call_with_retry(
                _attempt,
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(_RetryableInventoryError,),
                on_attempt_failure=_on_attempt_failure,
            )
        except _RetryableInventoryError as exc:
            raise DependencyUnavailableError(
                "Inventory is unavailable", {"dependency": "inventory"}
            ) from exc


def _error_data(response) -> dict:
    try:
        data = response.json().get("data")
    except (ValueError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}

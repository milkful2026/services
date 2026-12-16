"""HTTP client for Catalog's public `GET /products/{id}` (MA-163 A4): is
each product on an offline sale still active? A direct-id lookup returns
inactive products too (with `isActive: false`); an unknown id is 404."""

import logging
from concurrent.futures import ThreadPoolExecutor

import requests
from requests.exceptions import RequestException
from shared.adapters.retry import call_with_retry

from domain.exceptions import DependencyUnavailableError

logger = logging.getLogger(__name__)

_MAX_PARALLEL = 10


class _RetryableCatalogError(Exception):
    pass


class HttpCatalogClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 2.0,
        max_retries: int = 1,
        backoff_base_seconds: float = 0.2,
        correlation_id: str = "",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds
        self._correlation_id = correlation_id

    def active_products(self, product_ids: list[str]) -> set[str]:
        """The subset of `product_ids` that exist and are active."""
        if not product_ids:
            return set()
        with ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, len(product_ids))) as pool:
            results = list(pool.map(self._is_active, product_ids))
        return {pid for pid, active in zip(product_ids, results, strict=True) if active}

    def _is_active(self, product_id: str) -> bool:
        url = f"{self._base_url}/products/{requests.utils.quote(product_id, safe='')}"

        def _attempt() -> bool:
            try:
                response = requests.get(
                    url, timeout=self._timeout_seconds, headers={"x-request-id": self._correlation_id}
                )
            except RequestException as exc:
                raise _RetryableCatalogError(str(exc)) from exc
            if response.status_code == 404:
                return False
            if response.status_code != 200:
                raise _RetryableCatalogError(f"Catalog returned HTTP {response.status_code}")
            try:
                return response.json()["data"].get("isActive") is True
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise _RetryableCatalogError(f"malformed Catalog body: {exc}") from exc

        try:
            return call_with_retry(
                _attempt,
                max_retries=self._max_retries,
                backoff_base_seconds=self._backoff_base_seconds,
                retryable_exceptions=(_RetryableCatalogError,),
                on_attempt_failure=lambda exc, attempt: logger.error(
                    "catalog_client.get_product failed",
                    extra={"correlationId": self._correlation_id, "attempt": attempt, "error": str(exc)},
                ),
            )
        except _RetryableCatalogError as exc:
            raise DependencyUnavailableError(
                "Catalog is unavailable", {"dependency": "catalog"}
            ) from exc

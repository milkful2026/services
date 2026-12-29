"""Abstract adapter interfaces (Protocols). Domain code depends on these
only, never on `requests` directly — matches catalog's own
adapters/interfaces.py convention."""

from typing import Protocol

from domain.models import ProductPricing


class CatalogClientPort(Protocol):
    def get_product_pricing(self, product_id: str, correlation_id: str = "") -> ProductPricing:
        """Returns the product's current B2C price and its GST rate (None
        when not set in Catalog). Raises
        [ProductPricingUnknownError][domain.exceptions.ProductPricingUnknownError]
        if Catalog Service has no such product,
        [ServiceUnavailableError][domain.exceptions.ServiceUnavailableError]
        if Catalog Service is unreachable after retries, or
        [CatalogIntegrationError][domain.exceptions.CatalogIntegrationError]
        if it returned something pricing-offer can't use."""
        ...

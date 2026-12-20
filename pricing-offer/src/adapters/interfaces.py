"""Abstract adapter interfaces (Protocols). Domain code depends on these
only, never on `requests` directly — matches catalog's own
adapters/interfaces.py convention."""

from typing import Protocol

from domain.models import CatalogProduct


class CatalogClientPort(Protocol):
    def get_product(self, product_id: str, correlation_id: str = "") -> CatalogProduct:
        """Returns the product's current B2C price, name and tax
        classification (MA-158 FR-1). Raises
        [ProductPricingUnknownError][domain.exceptions.ProductPricingUnknownError]
        if Catalog Service has no such product,
        [ServiceUnavailableError][domain.exceptions.ServiceUnavailableError]
        if Catalog Service is unreachable after retries, or
        [CatalogIntegrationError][domain.exceptions.CatalogIntegrationError]
        if it returned something pricing-offer can't use."""
        ...

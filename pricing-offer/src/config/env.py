"""Environment configuration, validated at import time (cold start).
Deliberately smaller than every other service's Settings — this build has
no database and no AWS dependency at all (see README's "Scope" section),
so there's nothing here to source from a bootstrap-generated `.env.local`
the way catalog/user/inventory do. Every field has a local-dev default, so a
bare `python src/main.py` with no environment configured at all still
runs correctly against a locally-running Catalog Service.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PRICING_")

    catalog_base_url: str = "http://localhost:8003"
    catalog_timeout_seconds: float = 5.0

    # MA-158 FR-2 — Milkful's registered GST state. A delivery address in
    # this state is intra-state (CGST+SGST), anything else is IGST. Must
    # match Invoice Service's INVOICE_SELLER_STATE (MA-160 FR-7). The
    # default is a local-dev placeholder; Finance supplies the real value.
    seller_state: str = "Karnataka"

    # MA-158 FR-1 — when true, a product without a usable hsnCode/taxRate
    # fails the quote (422 PRODUCT_TAX_DATA_MISSING). Must be true in every
    # non-local environment; local-dev keeps it false so unclassified
    # products still quote at `default_tax_rate_percent`.
    require_tax_data: bool = False

    # Only used for unclassified products when require_tax_data is false.
    default_tax_rate_percent: float = 5.0

    # Flat per-order delivery fee — MA-122 doesn't specify a real fee
    # schedule (distance/weight-based, free-above-threshold, etc.). It is
    # the amount the customer pays, GST included (MA-158 FR-4).
    delivery_fee: float = 20.0
    # MA-158 FR-4 — SAC code and GST rate for the delivery fee line.
    # Placeholders pending Finance confirmation.
    delivery_fee_sac: str = "996813"
    delivery_fee_tax_rate_percent: float = 18.0


def get_settings() -> Settings:
    """Instantiated lazily so tests can inject env vars before first access."""
    return Settings()

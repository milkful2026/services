"""Environment configuration, validated at import time (cold start)."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Local dev populates real env vars (including the standard
    # AWS_ENDPOINT_URL botocore already reads natively) by loading
    # services/local-dev/catalog/.env.local at the process entrypoint —
    # see src/main.py — not via any local-dev-specific wiring here. This
    # class is identical in every environment.
    model_config = SettingsConfigDict(env_prefix="CATALOG_")

    database_url: str  # postgresql+psycopg2://... in prod, sqlite:// in tests
    aws_region: str = "ap-south-1"

    stock_changed_queue_url: str = ""

    # MA-156 (MA-42) — CatalogUpdated publish, mirrors Inventory's own
    # event_bus_name/event_source fields exactly.
    event_bus_name: str = "default"
    event_source: str = "catalog"

    # Product image uploads (PUT /admin/products/{id}/image). Empty bucket
    # = uploads unavailable (503). The public base URL is what the portal
    # and the app load images from: CloudFront in production, the bucket's
    # own URL in local dev; the stored image URL is "<base>/<key>".
    image_bucket: str = ""
    image_public_base_url: str = ""
    image_max_bytes: int = 5 * 1024 * 1024

    # Note: local-dev CORS support (CATALOG_CORS_ALLOW_ALL) is read
    # directly from os.environ in handlers/app.py, not through this
    # class — matches inventory/src/handlers/app.py's own documented
    # reasoning (Settings' eager validation of every required field at
    # construction time is unsafe to trigger at module-import time).


def get_settings() -> Settings:
    """Instantiated lazily so tests can inject env vars before first access."""
    return Settings()

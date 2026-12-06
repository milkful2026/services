"""FastAPI dependency wiring — the composition root. `lru_cache` gives a
per-process singleton (reused across requests in the same Fargate task),
while still letting tests cleanly override via `app.dependency_overrides`
without needing to reset any global state."""

from functools import lru_cache

from sqlalchemy import create_engine

from adapters.catalog_event_publisher import EventBridgeCatalogEventPublisher
from adapters.image_processor import PillowImageProcessor
from adapters.image_storage import S3ImageStorage
from adapters.product_repository import SqlAlchemyProductRepository
from config.env import get_settings
from domain.catalog_service import CatalogService


@lru_cache
def get_catalog_service() -> CatalogService:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    repository = SqlAlchemyProductRepository(engine)
    publisher = EventBridgeCatalogEventPublisher(
        settings.event_bus_name, settings.event_source, settings.aws_region
    )
    image_storage = S3ImageStorage(settings.image_bucket, settings.aws_region) if settings.image_bucket else None
    return CatalogService(
        repository,
        publisher,
        image_storage=image_storage,
        image_public_base_url=settings.image_public_base_url,
        image_max_bytes=settings.image_max_bytes,
        image_processor=PillowImageProcessor(),
    )

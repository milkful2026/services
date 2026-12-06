"""Catalog read/search orchestration (MA-116 FR-1-3, MA-117 FR-1),
StockChanged application (MA-116 FR-5), and admin product/category
writes (MA-156/MA-42). Thin — most of the actual query logic lives in
the repository adapter; this layer's job is validating inputs and
translating "not found"/invalid input into the right domain exception.
"""

import uuid
from datetime import datetime

from adapters.interfaces import (
    CatalogEventPublisherPort,
    ImageProcessorPort,
    ImageStoragePort,
    ProductRepositoryPort,
)
from domain.exceptions import (
    CategoryNotFoundError,
    ProductNotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from domain.models import Category, Page, Product, SearchFilters, SortOrder

# Columns that are NOT NULL in products_table (migrations/0001 + 0003) —
# used by update_product() to reject an explicit JSON `null` for one of
# these with a 400, rather than letting it reach the DB as `SET col =
# NULL` and surface as a 503 from the resulting constraint violation.
# Maps to the field's wire (camelCase) name, so the resulting
# ValidationError message matches every other validation message here
# (`priceB2c must be...`, not `price_b2c must be...`). `price_b2b`/
# `image_url`/`tag`/`hsn_code`/`tax_rate` are deliberately absent — those
# columns are nullable, so `null` for them is legitimate.
_NOT_NULLABLE_PRODUCT_FIELDS = {
    "category_id": "categoryId",
    "name": "name",
    "description": "description",
    "unit": "unit",
    "price_b2c": "priceB2c",
    "subscription_eligible": "subscriptionEligible",
    "is_veg": "isVeg",
    "is_organic": "isOrganic",
    "is_active": "isActive",
}
# Same reasoning for categories_table (migrations/0001) — all three
# columns this API can edit are NOT NULL.
_NOT_NULLABLE_CATEGORY_FIELDS = {"name": "name", "icon_name": "iconName", "sort_order": "sortOrder"}

# Accepted product image types, identified by their leading bytes (not the
# client's Content-Type, which can say anything): type -> file extension.
_IMAGE_SIGNATURES: tuple[tuple[str, str, bytes], ...] = (
    ("image/jpeg", "jpg", b"\xff\xd8\xff"),
    ("image/png", "png", b"\x89PNG\r\n\x1a\n"),
)


def detect_image_type(data: bytes) -> tuple[str, str] | None:
    """(content type, extension) for a JPEG, PNG or WebP, else None."""
    for content_type, ext, signature in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return content_type, ext
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


class CatalogService:
    def __init__(
        self,
        repository: ProductRepositoryPort,
        event_publisher: CatalogEventPublisherPort | None = None,
        image_storage: ImageStoragePort | None = None,
        image_public_base_url: str = "",
        image_max_bytes: int = 5 * 1024 * 1024,
        image_processor: ImageProcessorPort | None = None,
    ) -> None:
        self._repository = repository
        self._event_publisher = event_publisher
        self._image_storage = image_storage
        self._image_public_base_url = image_public_base_url.rstrip("/")
        self._image_max_bytes = image_max_bytes
        self._image_processor = image_processor

    def upload_product_image(self, product_id: str, admin_id: str, data: bytes) -> Product:
        """Stores a new image for the product and points its image URL at
        it, through update_product so the change is in the audit trail like
        any other edit. Only JPEG, PNG and WebP, checked from the bytes
        themselves, up to the size limit. The image is resized for the app
        (see adapters/image_processor.py) before it's stored. The product
        must exist first, so nothing is stored for an unknown product."""
        if self._image_storage is None or self._image_processor is None or not self._image_public_base_url:
            raise ServiceUnavailableError("Image uploads aren't set up on this server")
        if not data:
            raise ValidationError("Choose an image to upload")
        if len(data) > self._image_max_bytes:
            limit_mb = self._image_max_bytes / (1024 * 1024)
            raise ValidationError(f"Image must be {limit_mb:g} MB or smaller")
        detected = detect_image_type(data)
        if detected is None:
            raise ValidationError("Upload a JPG, PNG or WebP image")
        self.get_product(product_id)  # 404 before anything is processed or stored
        processed = self._image_processor.prepare_product_image(data)
        key = f"products/{product_id}/{uuid.uuid4().hex}.{processed.extension}"
        self._image_storage.put(key, processed.data, processed.content_type)
        try:
            # update_product also removes the image this one replaces.
            return self.update_product(
                product_id, admin_id, "Image uploaded", image_url=f"{self._image_public_base_url}/{key}"
            )
        except Exception:
            # The product wasn't pointed at the new image, so it's unused.
            self._image_storage.delete_quietly(key)
            raise

    def _own_image_key(self, image_url: str | None) -> str | None:
        """The storage key of an image URL this service stored, or None for
        an outside URL (never deleted: it isn't ours)."""
        prefix = f"{self._image_public_base_url}/"
        if image_url and image_url.startswith(prefix):
            return image_url[len(prefix):]
        return None

    def get_categories(self) -> list[Category]:
        return self._repository.get_categories()

    def get_products(self, category_id: str) -> list[Product]:
        return self._repository.get_products(category_id)

    def get_product(self, product_id: str) -> Product:
        product = self._repository.get_product(product_id)
        if product is None:
            raise ProductNotFoundError(f"No product with id {product_id!r}")
        return product

    def search(
        self,
        query: str | None,
        filters: SearchFilters | None,
        sort: SortOrder | None,
    ) -> list[Product]:
        return self._repository.search(query, filters, sort)

    def apply_stock_change(
        self,
        product_id: str,
        event_id: str,
        stock_state: str,
        available_from,
        occurred_at: datetime | None = None,
    ) -> bool:
        """MA-116 FR-5. Unknown productId is deliberately a silent no-op,
        not an error — per this service's own spec's Edge Cases table:
        "could be a race with product creation, or a productId typo
        upstream", not worth failing the whole consumer over. Returns
        whether the update was actually applied (False for a redelivered
        duplicate `event_id`, a stale out-of-order `occurred_at`, or an
        unknown product), purely so the SQS consumer can log a clearer
        message — not otherwise acted on."""
        return self._repository.apply_stock_change(
            product_id, event_id, stock_state, available_from, occurred_at
        )

    # --- MA-156 (MA-42): admin write API ----------------------------------

    def create_product(self, admin_id: str, reason: str | None, **fields) -> Product:
        """FR-1. `fields` keys are the snake_case subset of
        `_WRITABLE_PRODUCT_FIELDS` — translation from the wire's
        camelCase happens at the handler/DTO layer, not here."""
        self._validate_category(fields.get("category_id"))
        self._validate_price(fields.get("price_b2c"))
        self._validate_non_empty("name", fields.get("name"))
        self._validate_non_empty("unit", fields.get("unit"))

        product = self._repository.create_product(str(uuid.uuid4()), admin_id, reason, **fields)
        if self._event_publisher is not None:
            # §11 Risk 1 / §4 FR-1: a publish failure must not undo the
            # already-committed product row — the adapter itself logs and
            # swallows it (see catalog_event_publisher.py), never raises.
            self._event_publisher.publish_catalog_updated(product.id)
        return product

    def update_product(self, product_id: str, admin_id: str, reason: str | None, **changes) -> Product:
        """FR-2. No `CatalogUpdated` publish on edit (Inventory's consumer
        only cares that the product exists, once, on create)."""
        self._reject_null_for_not_nullable(changes, _NOT_NULLABLE_PRODUCT_FIELDS)
        if "category_id" in changes:
            self._validate_category(changes["category_id"])
        if "price_b2c" in changes:
            self._validate_price(changes["price_b2c"])
        if "name" in changes:
            self._validate_non_empty("name", changes["name"])
        if "unit" in changes:
            self._validate_non_empty("unit", changes["unit"])

        previous_url = None
        if "image_url" in changes and self._image_storage is not None:
            current = self._repository.get_product(product_id)
            previous_url = current.image_url if current is not None else None
        updated = self._repository.update_product(product_id, admin_id, reason, **changes)
        # A stored image the product no longer points at is unused: remove it
        # (upload replacing it, an edit clearing or changing the URL).
        if "image_url" in changes and self._image_storage is not None:
            old_key = self._own_image_key(previous_url)
            if old_key is not None and old_key != self._own_image_key(changes["image_url"]):
                self._image_storage.delete_quietly(old_key)
        return updated

    def create_category(self, name: str, icon_name: str, sort_order: int = 0) -> Category:
        return self._repository.create_category(
            str(uuid.uuid4()), name=name, icon_name=icon_name, sort_order=sort_order
        )

    def update_category(self, category_id: str, **changes) -> Category:
        self._reject_null_for_not_nullable(changes, _NOT_NULLABLE_CATEGORY_FIELDS)
        return self._repository.update_category(category_id, **changes)

    def list_products_admin(
        self, category_id: str | None, is_active: bool | None, page: int, page_size: int
    ) -> Page:
        return self._repository.list_products_admin(category_id, is_active, page, page_size)

    def get_audit_log(self, product_id: str, page: int, page_size: int) -> Page:
        return self._repository.get_audit_log(product_id, page, page_size)

    # --- internal ----------------------------------------------------------

    @staticmethod
    def _reject_null_for_not_nullable(changes: dict, not_nullable_fields: dict) -> None:
        """A PATCH field present in `changes` with value `None` means the
        caller sent an explicit JSON `null` (every field on
        UpdateProductRequest/UpdateCategoryRequest is `Optional`, so
        `to_changes()`'s `model_fields_set` check already told us this
        key was actually present on the wire, not merely omitted). For a
        NOT NULL column that must be rejected as a 400 here — otherwise
        it reaches the DB as `SET col = NULL` and surfaces as a 503 from
        the resulting constraint violation instead."""
        for field, wire_name in not_nullable_fields.items():
            if field in changes and changes[field] is None:
                raise ValidationError(f"{wire_name} must not be null")

    def _validate_category(self, category_id: str | None) -> None:
        if category_id is not None and not self._repository.category_exists(category_id):
            raise CategoryNotFoundError(f"Unknown category {category_id!r}")

    @staticmethod
    def _validate_price(price_b2c) -> None:
        if price_b2c is not None and price_b2c <= 0:
            raise ValidationError("priceB2c must be a positive number")

    @staticmethod
    def _validate_non_empty(field_name: str, value: str | None) -> None:
        if value is not None and not value.strip():
            raise ValidationError(f"{field_name} must not be empty")

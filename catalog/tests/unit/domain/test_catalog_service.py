import pytest

from domain.catalog_service import CatalogService
from domain.exceptions import CategoryNotFoundError, ProductNotFoundError, ValidationError
from domain.models import Category, Product, StockState


class FakeProductRepository:
    def __init__(
        self,
        categories=None,
        products=None,
        product=None,
        search_results=None,
        existing_category_ids=None,
    ):
        self.categories = categories or []
        self.products = products or []
        self.product = product
        self.search_results = search_results or []
        self.existing_category_ids = (
            {"milk"} if existing_category_ids is None else existing_category_ids
        )
        self.requested_category_ids: list[str] = []
        self.search_calls: list[tuple] = []
        self.stock_change_calls: list[tuple] = []
        self.apply_stock_change_returns = True
        self.create_product_calls: list[tuple] = []
        self.update_product_calls: list[tuple] = []
        self.created_product = product
        self.updated_product = product

    def get_categories(self):
        return self.categories

    def get_products(self, category_id):
        self.requested_category_ids.append(category_id)
        return self.products

    def get_product(self, product_id):
        return self.product

    def search(self, query, filters, sort):
        self.search_calls.append((query, filters, sort))
        return self.search_results

    def apply_stock_change(
        self, product_id, event_id, stock_state, available_from, occurred_at=None
    ):
        self.stock_change_calls.append(
            (product_id, event_id, stock_state, available_from, occurred_at)
        )
        return self.apply_stock_change_returns

    def category_exists(self, category_id):
        return category_id in self.existing_category_ids

    def create_product(self, product_id, admin_id, reason, **fields):
        self.create_product_calls.append((product_id, admin_id, reason, fields))
        return self.created_product

    def update_product(self, product_id, admin_id, reason, **changes):
        self.update_product_calls.append((product_id, admin_id, reason, changes))
        return self.updated_product

    def create_category(self, category_id, **fields):
        return Category(id=category_id, name=fields["name"], icon_name=fields["icon_name"])

    def update_category(self, category_id, **changes):
        return Category(id=category_id, name=changes.get("name", "x"), icon_name="icon")

    def list_products_admin(self, category_id, is_active, page, page_size):
        return None

    def get_audit_log(self, product_id, page, page_size):
        return None


class FakeEventPublisher:
    def __init__(self):
        self.published: list[str] = []

    def publish_catalog_updated(self, product_id):
        self.published.append(product_id)


_MILK = Category(id="milk", name="Fresh Milk", icon_name="milk")
_COW_MILK = Product(
    id="cow-milk",
    category_id="milk",
    name="Cow Milk",
    description="",
    unit="1L Bottle",
    price_b2c=68,
    price_b2b=None,
    image_url=None,
    tag=None,
    subscription_eligible=False,
    is_veg=True,
    is_organic=False,
    stock_state=StockState.IN_STOCK,
    available_from=None,
)


def test_get_categories_delegates_to_repository():
    repo = FakeProductRepository(categories=[_MILK])
    service = CatalogService(repo)

    assert service.get_categories() == [_MILK]


def test_get_products_delegates_with_category_id():
    repo = FakeProductRepository(products=[_COW_MILK])
    service = CatalogService(repo)

    result = service.get_products("milk")

    assert result == [_COW_MILK]
    assert repo.requested_category_ids == ["milk"]


def test_get_product_raises_not_found_for_missing_product():
    repo = FakeProductRepository(product=None)
    service = CatalogService(repo)

    with pytest.raises(ProductNotFoundError):
        service.get_product("nonexistent")


def test_get_product_returns_the_product_when_found():
    repo = FakeProductRepository(product=_COW_MILK)
    service = CatalogService(repo)

    assert service.get_product("cow-milk") == _COW_MILK


def test_search_delegates_query_filters_sort():
    repo = FakeProductRepository(search_results=[_COW_MILK])
    service = CatalogService(repo)

    result = service.search("cow", None, None)

    assert result == [_COW_MILK]
    assert repo.search_calls == [("cow", None, None)]


def test_apply_stock_change_delegates_and_returns_repository_result():
    repo = FakeProductRepository()
    repo.apply_stock_change_returns = False
    service = CatalogService(repo)

    result = service.apply_stock_change("cow-milk", "evt-1", "OUT_OF_STOCK", None)

    assert result is False
    assert repo.stock_change_calls == [("cow-milk", "evt-1", "OUT_OF_STOCK", None, None)]


# --- MA-156 (MA-42): admin write API ----------------------------------------


def test_create_product_rejects_unknown_category():
    repo = FakeProductRepository(existing_category_ids=set())
    service = CatalogService(repo)

    with pytest.raises(CategoryNotFoundError):
        service.create_product("admin-1", None, category_id="milk", name="X", unit="1L", price_b2c=10)

    assert repo.create_product_calls == []


def test_create_product_rejects_non_positive_price():
    repo = FakeProductRepository()
    service = CatalogService(repo)

    with pytest.raises(ValidationError):
        service.create_product("admin-1", None, category_id="milk", name="X", unit="1L", price_b2c=0)

    assert repo.create_product_calls == []


def test_create_product_rejects_empty_name_or_unit():
    repo = FakeProductRepository()
    service = CatalogService(repo)

    with pytest.raises(ValidationError):
        service.create_product("admin-1", None, category_id="milk", name="  ", unit="1L", price_b2c=10)
    with pytest.raises(ValidationError):
        service.create_product("admin-1", None, category_id="milk", name="X", unit=" ", price_b2c=10)


def test_create_product_delegates_to_repository_and_publishes_catalog_updated():
    repo = FakeProductRepository(product=_COW_MILK)
    publisher = FakeEventPublisher()
    service = CatalogService(repo, publisher)

    result = service.create_product(
        "admin-1", "new SKU", category_id="milk", name="X", unit="1L", price_b2c=10
    )

    assert result == _COW_MILK
    assert len(repo.create_product_calls) == 1
    _, admin_id, reason, fields = repo.create_product_calls[0]
    assert admin_id == "admin-1"
    assert reason == "new SKU"
    assert fields["category_id"] == "milk"
    assert publisher.published == [_COW_MILK.id]


def test_create_product_with_no_publisher_does_not_raise():
    repo = FakeProductRepository(product=_COW_MILK)
    service = CatalogService(repo)  # no event_publisher passed

    service.create_product("admin-1", None, category_id="milk", name="X", unit="1L", price_b2c=10)


def test_update_product_rejects_non_positive_price():
    repo = FakeProductRepository()
    service = CatalogService(repo)

    with pytest.raises(ValidationError):
        service.update_product("cow-milk", "admin-1", None, price_b2c=-5)

    assert repo.update_product_calls == []


@pytest.mark.parametrize(
    "field",
    [
        "category_id",
        "name",
        "description",
        "unit",
        "price_b2c",
        "subscription_eligible",
        "is_veg",
        "is_organic",
        "is_active",
    ],
)
def test_update_product_rejects_explicit_null_for_not_nullable_fields(field):
    # Regression (code review finding): an explicit JSON `null` for a
    # NOT NULL column was previously indistinguishable from "field
    # omitted" (validation skipped on None), reaching the DB as `SET
    # col = NULL` and surfacing as a 503 constraint-violation error
    # instead of a 400.
    repo = FakeProductRepository()
    service = CatalogService(repo)

    with pytest.raises(ValidationError):
        service.update_product("cow-milk", "admin-1", None, **{field: None})

    assert repo.update_product_calls == []


def test_update_product_allows_null_for_nullable_fields():
    repo = FakeProductRepository(product=_COW_MILK)
    service = CatalogService(repo)

    service.update_product(
        "cow-milk", "admin-1", None, price_b2b=None, image_url=None, tag=None,
        hsn_code=None, tax_rate=None,
    )

    assert len(repo.update_product_calls) == 1


def test_update_category_rejects_explicit_null_for_not_nullable_fields():
    repo = FakeProductRepository()
    service = CatalogService(repo)

    with pytest.raises(ValidationError):
        service.update_category("milk", name=None)


def test_update_product_rejects_unknown_category():
    repo = FakeProductRepository(existing_category_ids=set())
    service = CatalogService(repo)

    with pytest.raises(CategoryNotFoundError):
        service.update_product("cow-milk", "admin-1", None, category_id="curd")


def test_update_product_does_not_publish_catalog_updated():
    repo = FakeProductRepository(product=_COW_MILK)
    publisher = FakeEventPublisher()
    service = CatalogService(repo, publisher)

    service.update_product("cow-milk", "admin-1", "price change", price_b2c=75)

    assert publisher.published == []


def test_update_product_allows_isactive_without_other_fields():
    repo = FakeProductRepository(product=_COW_MILK)
    service = CatalogService(repo)

    service.update_product("cow-milk", "admin-1", "deactivate", is_active=False)

    assert repo.update_product_calls[0][3] == {"is_active": False}


def test_create_category_delegates_to_repository():
    repo = FakeProductRepository()
    service = CatalogService(repo)

    category = service.create_category("New Cat", "icon", 5)

    assert category.name == "New Cat"
    assert category.icon_name == "icon"


def test_update_category_delegates_to_repository():
    repo = FakeProductRepository()
    service = CatalogService(repo)

    category = service.update_category("milk", name="Renamed")

    assert category.name == "Renamed"


# --- Product image upload ---------------------------------------------------

from domain.catalog_service import detect_image_type  # noqa: E402
from domain.exceptions import ServiceUnavailableError  # noqa: E402

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32


class FakeImageProcessor:
    """Stands in for Pillow: records what it was given, returns WebP."""

    def __init__(self):
        self.received: list[bytes] = []

    def prepare_product_image(self, data):
        from adapters.image_processor import ProcessedImage

        self.received.append(data)
        return ProcessedImage(data=b"resized-webp", content_type="image/webp", extension="webp", width=800, height=600)


class FakeImageStorage:
    def __init__(self):
        self.stored: list[tuple[str, int, str]] = []

    def put(self, key, data, content_type):
        self.stored.append((key, len(data), content_type))

    def delete_quietly(self, key):
        pass


def _image_service(product=_COW_MILK, max_bytes=1024):
    repo = FakeProductRepository(product=product)
    storage = FakeImageStorage()
    processor = FakeImageProcessor()
    service = CatalogService(
        repo,
        image_storage=storage,
        image_public_base_url="https://img.example.com/",
        image_max_bytes=max_bytes,
        image_processor=processor,
    )
    service.processor = processor  # for assertions
    return service, repo, storage


@pytest.mark.parametrize(
    "data,expected",
    [(_PNG, ("image/png", "png")), (_JPEG, ("image/jpeg", "jpg")), (_WEBP, ("image/webp", "webp")), (b"GIF89a....", None)],
)
def test_detect_image_type_reads_the_bytes(data, expected):
    assert detect_image_type(data) == expected


def test_upload_stores_the_resized_image_and_points_the_product_at_it():
    service, repo, storage = _image_service()

    service.upload_product_image("cow-milk", "admin-1", _PNG)

    assert service.processor.received == [_PNG]  # the original goes to the resizer
    key, size, content_type = storage.stored[0]  # the resized WebP is what's stored
    assert key.startswith("products/cow-milk/") and key.endswith(".webp")
    assert (size, content_type) == (len(b"resized-webp"), "image/webp")
    # Saved through the audited update path, with the public URL.
    product_id, admin_id, reason, changes = repo.update_product_calls[0]
    assert (product_id, admin_id, reason) == ("cow-milk", "admin-1", "Image uploaded")
    assert changes == {"image_url": f"https://img.example.com/{key}"}


def test_each_upload_gets_a_new_key():
    service, _, storage = _image_service()

    service.upload_product_image("cow-milk", "admin-1", _JPEG)
    service.upload_product_image("cow-milk", "admin-1", _JPEG)

    assert storage.stored[0][0] != storage.stored[1][0]


@pytest.mark.parametrize("data", [b"", b"just some text, not an image", b"GIF89a" + b"\x00" * 20])
def test_non_images_are_refused_and_nothing_is_stored(data):
    service, repo, storage = _image_service()

    with pytest.raises(ValidationError):
        service.upload_product_image("cow-milk", "admin-1", data)

    assert storage.stored == [] and repo.update_product_calls == []


def test_oversized_images_are_refused():
    service, _, storage = _image_service(max_bytes=16)

    with pytest.raises(ValidationError, match="MB or smaller"):
        service.upload_product_image("cow-milk", "admin-1", _PNG)

    assert storage.stored == []


def test_unknown_product_stores_nothing():
    service, _, storage = _image_service(product=None)

    with pytest.raises(ProductNotFoundError):
        service.upload_product_image("nope", "admin-1", _PNG)

    assert storage.stored == []


def test_uploads_unavailable_when_storage_is_not_configured():
    service = CatalogService(FakeProductRepository(product=_COW_MILK))

    with pytest.raises(ServiceUnavailableError):
        service.upload_product_image("cow-milk", "admin-1", _PNG)


class _DeletingStorage(FakeImageStorage):
    def __init__(self):
        super().__init__()
        self.deleted: list[str] = []

    def delete_quietly(self, key):
        self.deleted.append(key)


def test_failed_save_removes_the_new_image():
    repo = FakeProductRepository(product=_COW_MILK)
    storage = _DeletingStorage()
    service = CatalogService(
        repo, image_storage=storage, image_public_base_url="https://img.example.com",
        image_processor=FakeImageProcessor(),
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("db down")

    repo.update_product = _boom
    with pytest.raises(RuntimeError):
        service.upload_product_image("cow-milk", "admin-1", _PNG)

    assert storage.deleted == [storage.stored[0][0]]


def test_replacing_our_own_image_deletes_the_old_file_but_not_outside_urls():
    from dataclasses import replace

    storage = _DeletingStorage()
    ours = replace(_COW_MILK, image_url="https://img.example.com/products/cow-milk/old.webp")
    service = CatalogService(
        FakeProductRepository(product=ours), image_storage=storage,
        image_public_base_url="https://img.example.com", image_processor=FakeImageProcessor(),
    )
    service.upload_product_image("cow-milk", "admin-1", _PNG)
    assert storage.deleted == ["products/cow-milk/old.webp"]

    outside = replace(_COW_MILK, image_url="https://elsewhere.example.com/cow.jpg")
    storage2 = _DeletingStorage()
    service2 = CatalogService(
        FakeProductRepository(product=outside), image_storage=storage2,
        image_public_base_url="https://img.example.com", image_processor=FakeImageProcessor(),
    )
    service2.upload_product_image("cow-milk", "admin-1", _PNG)
    assert storage2.deleted == []


def test_clearing_the_image_through_an_edit_deletes_our_file():
    from dataclasses import replace

    storage = _DeletingStorage()
    ours = replace(_COW_MILK, image_url="https://img.example.com/products/cow-milk/old.webp")
    service = CatalogService(
        FakeProductRepository(product=ours), image_storage=storage,
        image_public_base_url="https://img.example.com", image_processor=FakeImageProcessor(),
    )

    service.update_product("cow-milk", "admin-1", "no image", image_url=None)

    assert storage.deleted == ["products/cow-milk/old.webp"]


def test_editing_other_fields_never_deletes_the_image():
    from dataclasses import replace

    storage = _DeletingStorage()
    ours = replace(_COW_MILK, image_url="https://img.example.com/products/cow-milk/old.webp")
    service = CatalogService(
        FakeProductRepository(product=ours), image_storage=storage,
        image_public_base_url="https://img.example.com", image_processor=FakeImageProcessor(),
    )

    service.update_product("cow-milk", "admin-1", "rename", name="Cow Milk 1L")

    assert storage.deleted == []

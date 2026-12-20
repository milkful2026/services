from decimal import Decimal

import pytest

from domain.exceptions import (
    InvalidRequestError,
    ProductPricingUnknownError,
    ProductTaxDataMissingError,
)
from domain.models import CatalogProduct, Frequency, QuoteLineItem, SupplyType
from domain.pricing_service import PricingService

MILK = CatalogProduct(price=68.0, name="Cow Milk", hsn_code="0401", tax_rate=Decimal("0"))
CURD = CatalogProduct(price=45.0, name="Fresh Curd", hsn_code="0403", tax_rate=Decimal("5"))
GHEE = CatalogProduct(price=650.0, name="Cow Ghee", hsn_code="0405", tax_rate=Decimal("5"))
UNCLASSIFIED = CatalogProduct(price=40.0, name="Mystery", hsn_code=None, tax_rate=None)


class FakeCatalogClient:
    def __init__(self, products: dict[str, CatalogProduct] | None = None, error: Exception | None = None):
        self.products = products or {"cow-milk": MILK, "set-curd": CURD, "cow-ghee": GHEE}
        self.error = error
        self.requested_product_ids: list[str] = []

    def get_product(self, product_id: str, correlation_id: str = "") -> CatalogProduct:
        self.requested_product_ids.append(product_id)
        if self.error is not None:
            raise self.error
        return self.products[product_id]


def _service(catalog_client=None, require_tax_data=True, seller_state="Karnataka") -> PricingService:
    return PricingService(
        catalog_client=catalog_client or FakeCatalogClient(),
        seller_state=seller_state,
        delivery_fee=20.0,
        delivery_fee_sac="996813",
        delivery_fee_tax_rate_percent=18.0,
        require_tax_data=require_tax_data,
        fallback_tax_rate_percent=5.0,
    )


def _one_time(product_id: str, quantity: int = 1) -> QuoteLineItem:
    return QuoteLineItem(product_id=product_id, quantity=quantity, frequency=Frequency.ONE_TIME)


def test_mixed_cart_matches_the_spec_worked_example():
    # MA-158 FR-6: milk 68.00 @0% + curd 45.00 @5%, intra-state, fee 20 incl. 18%.
    result = _service().quote([_one_time("cow-milk"), _one_time("set-curd")], "Karnataka")

    milk, curd = result.lines
    assert (milk.taxable_paise, milk.tax_paise, milk.total_paise) == (6800, 0, 6800)
    assert milk.hsn_code == "0401"
    assert (curd.cgst_paise, curd.sgst_paise, curd.igst_paise, curd.total_paise) == (112, 113, 0, 4725)
    fee = result.fee_line
    assert (fee.gross_paise, fee.taxable_paise, fee.cgst_paise, fee.sgst_paise) == (2000, 1695, 152, 153)
    assert fee.sac_code == "996813"

    assert result.supply_type == SupplyType.INTRA_STATE
    assert result.place_of_supply_state == "Karnataka"
    assert result.net_payable_paise == 13525
    assert result.base_price == 113.0
    assert result.tax_amount == 2.25
    assert result.tax_rate == 1.99
    assert result.delivery_fee == 20.0
    assert result.net_payable == 135.25


def test_net_payable_always_equals_the_sum_of_lines_plus_fee():
    result = _service().quote([_one_time("cow-ghee", 3), _one_time("set-curd", 2)], "Kerala")

    assert result.net_payable_paise == sum(l.total_paise for l in result.lines) + result.fee_line.gross_paise
    assert round(result.net_payable * 100) == result.net_payable_paise


def test_another_state_is_inter_state_igst():
    result = _service().quote([_one_time("set-curd")], "Tamil Nadu")

    assert result.supply_type == SupplyType.INTER_STATE
    (curd,) = result.lines
    assert (curd.cgst_paise, curd.sgst_paise, curd.igst_paise) == (0, 0, 225)
    assert result.fee_line.igst_paise == 305


def test_state_comparison_ignores_case_and_spacing():
    result = _service().quote([_one_time("set-curd")], "  karnataka ")

    assert result.supply_type == SupplyType.INTRA_STATE
    assert result.place_of_supply_state == "karnataka"


def test_milk_only_cart_has_zero_tax_and_zero_effective_rate():
    result = _service().quote([_one_time("cow-milk", 2)], "Karnataka")

    assert result.tax_amount == 0.0
    assert result.tax_rate == 0.0
    assert result.net_payable == 156.0  # 136 + 20, fee GST is inside the 20


def test_daily_subscription_quote_includes_a_tax_and_delivery_inclusive_monthly_estimate():
    items = [QuoteLineItem(product_id="set-curd", quantity=1, frequency=Frequency.DAILY)]

    result = _service().quote(items, delivery_state="Karnataka")

    # 45 + 2.25 + 20 = 67.25 per delivery; monthly = 67.25 * 30
    assert result.net_payable == 67.25
    assert result.monthly_estimate == 2017.5


def test_alternate_days_uses_15_occurrences_per_month():
    items = [QuoteLineItem(product_id="cow-milk", quantity=1, frequency=Frequency.ALTERNATE_DAYS)]

    result = _service().quote(items, delivery_state="Karnataka")

    assert result.monthly_estimate == round(result.net_payable * 15, 2)


def test_lines_keep_request_order_and_every_product_is_fetched():
    catalog_client = FakeCatalogClient()
    result = _service(catalog_client).quote([_one_time("cow-ghee"), _one_time("cow-milk")], "Karnataka")

    assert [line.product_id for line in result.lines] == ["cow-ghee", "cow-milk"]
    assert sorted(catalog_client.requested_product_ids) == ["cow-ghee", "cow-milk"]


def test_mixed_frequencies_across_line_items_omit_the_monthly_estimate():
    items = [
        QuoteLineItem(product_id="cow-milk", quantity=1, frequency=Frequency.DAILY),
        QuoteLineItem(product_id="cow-ghee", quantity=1, frequency=Frequency.ONE_TIME),
    ]

    result = _service().quote(items, delivery_state="Karnataka")

    assert result.monthly_estimate is None


def test_unclassified_product_fails_the_quote_when_tax_data_is_required():
    catalog_client = FakeCatalogClient({"mystery": UNCLASSIFIED})

    with pytest.raises(ProductTaxDataMissingError) as exc_info:
        _service(catalog_client, require_tax_data=True).quote([_one_time("mystery")], "Karnataka")

    assert exc_info.value.details == {"productId": "mystery"}


def test_unclassified_product_uses_the_fallback_rate_when_not_required():
    catalog_client = FakeCatalogClient({"mystery": UNCLASSIFIED})

    result = _service(catalog_client, require_tax_data=False).quote([_one_time("mystery")], "Karnataka")

    (line,) = result.lines
    assert line.tax_rate == Decimal("5")
    assert line.hsn_code is None
    assert line.tax_paise == 200


def test_out_of_range_rate_is_treated_as_missing():
    bad = CatalogProduct(price=10.0, name="Bad", hsn_code="0401", tax_rate=Decimal("40"))

    with pytest.raises(ProductTaxDataMissingError):
        _service(FakeCatalogClient({"bad": bad})).quote([_one_time("bad")], "Karnataka")


def test_empty_items_is_rejected():
    with pytest.raises(InvalidRequestError):
        _service().quote([], delivery_state="Karnataka")


@pytest.mark.parametrize("state", [None, "", "   "])
def test_missing_delivery_state_is_rejected(state):
    with pytest.raises(InvalidRequestError):
        _service().quote([_one_time("cow-milk")], delivery_state=state)


def test_non_positive_quantity_is_rejected():
    with pytest.raises(InvalidRequestError):
        _service().quote([_one_time("cow-milk", 0)], delivery_state="Karnataka")


def test_unknown_product_propagates_product_pricing_unknown():
    catalog_client = FakeCatalogClient(error=ProductPricingUnknownError("no such product"))

    with pytest.raises(ProductPricingUnknownError):
        _service(catalog_client).quote([_one_time("ghost")], delivery_state="Karnataka")

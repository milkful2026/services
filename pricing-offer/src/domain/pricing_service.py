"""MA-101/MA-122 FR-1's `POST /pricing/quote` — the actual business logic
`quote_handler.py` calls, kept independent of FastAPI/pydantic entirely.

MA-158 (MA-38) made tax real:
- Each product is taxed at its own Catalog `taxRate`, with its `hsnCode`
  carried onto the line (FR-1). A product with no tax data either fails the
  quote (`require_tax_data`) or falls back to `fallback_tax_rate_percent`.
- `deliveryState` vs the seller's state decides CGST+SGST or IGST (FR-2).
- Catalog prices are pre-tax; GST is added on top (FR-3). The delivery fee
  is GST-inclusive, so customers pay the same fee as before (FR-4).
- Every amount is computed in integer paise; the original float fields are
  derived from the paise lines (FR-5), and the two must agree exactly.

Still deliberately smaller than MA-122's full design — see README "Scope"
(no Offers engine, no `CatalogUpdated` read model, no Redis cache).
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_HALF_UP, Decimal

from adapters.interfaces import CatalogClientPort
from domain.exceptions import InvalidRequestError, ProductTaxDataMissingError
from domain.models import (
    CatalogProduct,
    FeeLine,
    Frequency,
    Quote,
    QuoteLine,
    QuoteLineItem,
    SupplyType,
)
from domain.tax import exclusive_line, inclusive_fee, rupees_to_paise

logger = logging.getLogger(__name__)

# GST slabs top out at 28%; anything outside 0–28 is a data-entry error, so
# it is treated exactly like a missing rate (MA-158 §7).
_MAX_TAX_RATE = Decimal(28)


class PricingService:
    def __init__(
        self,
        catalog_client: CatalogClientPort,
        seller_state: str,
        delivery_fee: float,
        delivery_fee_sac: str = "996813",
        delivery_fee_tax_rate_percent: float = 18.0,
        require_tax_data: bool = True,
        fallback_tax_rate_percent: float = 5.0,
    ) -> None:
        self._catalog_client = catalog_client
        self._seller_state = _normalize_state(seller_state)
        self._delivery_fee_paise = rupees_to_paise(delivery_fee)
        self._delivery_fee_sac = delivery_fee_sac
        self._delivery_fee_tax_rate = Decimal(str(delivery_fee_tax_rate_percent))
        self._require_tax_data = require_tax_data
        self._fallback_tax_rate = Decimal(str(fallback_tax_rate_percent))

    def quote(
        self,
        items: list[QuoteLineItem],
        delivery_state: str | None,
        correlation_id: str = "",
    ) -> Quote:
        if not items:
            raise InvalidRequestError("items must not be empty")
        if not delivery_state or not delivery_state.strip():
            raise InvalidRequestError("deliveryState is required")
        for item in items:
            if item.quantity < 1:
                raise InvalidRequestError(f"quantity must be at least 1 (got {item.quantity})")

        # Fan out to Catalog concurrently — each item's HTTP call (with its
        # own retry/backoff) is independent, so N items shouldn't cost N×
        # a single item's latency. ThreadPoolExecutor.map preserves result
        # order to match `items`, regardless of completion order.
        with ThreadPoolExecutor(max_workers=len(items)) as executor:
            products = list(
                executor.map(
                    lambda item: self._catalog_client.get_product(item.product_id, correlation_id),
                    items,
                )
            )

        place_of_supply = delivery_state.strip()
        supply_type = (
            SupplyType.INTRA_STATE
            if _normalize_state(place_of_supply) == self._seller_state
            else SupplyType.INTER_STATE
        )

        lines = [
            self._line(item, product, supply_type, correlation_id)
            for item, product in zip(items, products, strict=True)
        ]
        fee = inclusive_fee(self._delivery_fee_paise, self._delivery_fee_tax_rate, supply_type)
        fee_line = FeeLine(
            sac_code=self._delivery_fee_sac,
            gross_paise=self._delivery_fee_paise,
            taxable_paise=fee.taxable_paise,
            tax_rate=self._delivery_fee_tax_rate,
            cgst_paise=fee.cgst_paise,
            sgst_paise=fee.sgst_paise,
            igst_paise=fee.igst_paise,
        )

        taxable_paise = sum(line.taxable_paise for line in lines)
        tax_paise = sum(line.tax_paise for line in lines)
        net_payable_paise = sum(line.total_paise for line in lines) + fee_line.gross_paise
        # FR-5's invariant — an arithmetic bug here would put a wrong figure
        # on a tax invoice, so fail loudly rather than return it.
        if net_payable_paise != taxable_paise + tax_paise + fee_line.gross_paise:
            raise AssertionError("quote lines do not sum to netPayablePaise")

        net_payable = net_payable_paise / 100
        logger.info(
            "pricing quote computed",
            extra={
                "correlationId": correlation_id,
                "supplyType": supply_type.value,
                "lineCount": len(lines),
                "netPayablePaise": net_payable_paise,
            },
        )
        return Quote(
            base_price=taxable_paise / 100,
            tax_amount=tax_paise / 100,
            tax_rate=_effective_rate(tax_paise, taxable_paise),
            delivery_fee=fee_line.gross_paise / 100,
            net_payable=net_payable,
            monthly_estimate=self._monthly_estimate(items, net_payable),
            net_payable_paise=net_payable_paise,
            supply_type=supply_type,
            place_of_supply_state=place_of_supply,
            lines=lines,
            fee_line=fee_line,
        )

    def _line(
        self,
        item: QuoteLineItem,
        product: CatalogProduct,
        supply_type: SupplyType,
        correlation_id: str,
    ) -> QuoteLine:
        tax_rate = product.tax_rate
        hsn_code = product.hsn_code
        if not hsn_code or tax_rate is None or not (0 <= tax_rate <= _MAX_TAX_RATE):
            if self._require_tax_data:
                raise ProductTaxDataMissingError(
                    "Product has no usable HSN code or tax rate",
                    details={"productId": item.product_id},
                )
            logger.warning(
                "pricing: product has no usable tax data, using fallback rate",
                extra={"correlationId": correlation_id, "productId": item.product_id},
            )
            if tax_rate is None or not (0 <= tax_rate <= _MAX_TAX_RATE):
                tax_rate = self._fallback_tax_rate
            hsn_code = hsn_code or None

        unit_price_paise = rupees_to_paise(product.price)
        taxed = exclusive_line(
            unit_price_paise=unit_price_paise,
            quantity=item.quantity,
            discount_paise=0,  # no Offers engine yet (MA-158 §3)
            tax_rate=tax_rate,
            supply_type=supply_type,
        )
        return QuoteLine(
            product_id=item.product_id,
            product_name=product.name,
            hsn_code=hsn_code,
            quantity=item.quantity,
            unit_price_paise=unit_price_paise,
            discount_paise=0,
            taxable_paise=taxed.taxable_paise,
            tax_rate=tax_rate,
            cgst_paise=taxed.cgst_paise,
            sgst_paise=taxed.sgst_paise,
            igst_paise=taxed.igst_paise,
        )

    def _monthly_estimate(self, items: list[QuoteLineItem], net_payable: float) -> float | None:
        # MA-122 FR-1's own PR #9 fix: the monthly estimate is
        # tax/delivery-inclusive — `net_payable × occurrences`, never unit
        # price alone. Only meaningful when every line item shares one
        # subscription frequency (see Quote's own docstring for why a
        # mixed-frequency request leaves this None rather than guessing).
        frequencies = {item.frequency for item in items}
        if len(frequencies) != 1:
            return None
        (frequency,) = frequencies
        if frequency == Frequency.ONE_TIME:
            return None
        return round(net_payable * frequency.monthly_occurrences, 2)


def _normalize_state(state: str) -> str:
    return " ".join(state.split()).casefold()


def _effective_rate(tax_paise: int, taxable_paise: int) -> float:
    """MA-158 FR-5 — `taxRate` is now the blended rate across the cart."""
    if taxable_paise == 0:
        return 0.0
    rate = (Decimal(tax_paise) * 100 / Decimal(taxable_paise)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return float(rate)

"""MA-101/MA-122 FR-1's `POST /pricing/quote` — the actual business logic
`quote_handler.py` calls, kept independent of FastAPI/pydantic entirely.

**Deliberately scoped down from MA-122's full merged spec** — see this
service's README "Scope" section for the complete list and reasoning.
The two simplifications that shape this file specifically:

- Tax is per line item, at the product's own GST rate as set in the admin
  portal (Catalog's `taxRate`, read live from `GET /products/{id}`). A
  product with no rate set falls back to
  [Settings.default_tax_rate_percent][config.env.Settings]. The delivery
  fee is not taxed.
- No CGST/SGST-vs-IGST split — the mobile client's `Quote` model
  (`lib/features/cart/models/quote.dart`) only has one `taxAmount`/
  `taxRate` pair; the split only affects how the *same* total tax is
  divided for GST reporting, not the total itself, so `deliveryState` is
  validated as present (per MA-122 FR-1's contract) but not otherwise
  used here.
"""

from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_HALF_UP, Decimal

from adapters.interfaces import CatalogClientPort
from domain.exceptions import InvalidRequestError
from domain.models import Frequency, Quote, QuoteLine, QuoteLineItem


class PricingService:
    def __init__(
        self,
        catalog_client: CatalogClientPort,
        default_tax_rate_percent: float,
        delivery_fee: float,
    ) -> None:
        self._catalog_client = catalog_client
        self._default_tax_rate_percent = default_tax_rate_percent
        self._delivery_fee = delivery_fee

    def quote(
        self,
        items: list[QuoteLineItem],
        delivery_state: str | None,
        correlation_id: str = "",
    ) -> Quote:
        if not items:
            raise InvalidRequestError("items must not be empty")
        if not delivery_state:
            # MA-122 FR-1: required for the real spec's CGST/SGST-vs-IGST
            # determination — this build doesn't use the value (see module
            # docstring) but still enforces its presence, so a caller
            # relying on the documented contract fails the same way it
            # would against the full implementation, not silently.
            raise InvalidRequestError("deliveryState is required")
        for item in items:
            if item.quantity < 1:
                raise InvalidRequestError(f"quantity must be at least 1 (got {item.quantity})")

        # Fan out to Catalog concurrently — each item's HTTP call (with its
        # own retry/backoff) is independent, so N items shouldn't cost N×
        # a single item's latency. ThreadPoolExecutor.map preserves result
        # order to match `items`, regardless of completion order.
        with ThreadPoolExecutor(max_workers=len(items)) as executor:
            pricings = list(
                executor.map(
                    lambda item: self._catalog_client.get_product_pricing(
                        item.product_id, correlation_id
                    ),
                    items,
                )
            )
        # Each line is taxed at its own product's rate and rounded to paise
        # on its own, so the cart total is the sum of what each line's
        # invoice row would show.
        line_bases: list[float] = []
        line_rates: list[float] = []
        lines: list[QuoteLine] = []
        tax_amount = 0.0
        for pricing, item in zip(pricings, items, strict=True):
            line_base = pricing.price * item.quantity
            rate = (
                pricing.tax_rate
                if pricing.tax_rate is not None
                else self._default_tax_rate_percent
            )
            line_tax = round(line_base * rate / 100, 2)
            line_bases.append(line_base)
            line_rates.append(rate)
            tax_amount += line_tax
            taxable_paise = _paise(line_base)
            tax_paise = _paise(line_tax)
            lines.append(
                QuoteLine(
                    product_id=item.product_id,
                    quantity=item.quantity,
                    unit_price_paise=_paise(pricing.price),
                    taxable_paise=taxable_paise,
                    tax_rate_percent=rate,
                    tax_paise=tax_paise,
                    total_paise=taxable_paise + tax_paise,
                )
            )
        base_price = round(sum(line_bases), 2)
        tax_amount = round(tax_amount, 2)
        net_payable = round(base_price + tax_amount + self._delivery_fee, 2)

        return Quote(
            base_price=base_price,
            tax_amount=tax_amount,
            tax_rate=_reported_rate(line_rates, base_price, tax_amount),
            delivery_fee=self._delivery_fee,
            net_payable=net_payable,
            monthly_estimate=self._monthly_estimate(items, net_payable),
            lines=lines,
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


def _reported_rate(line_rates: list[float], base_price: float, tax_amount: float) -> float:
    """The single `taxRate` the Quote contract carries: the rate itself when
    every line shares one, otherwise the effective (blended) rate of the
    whole cart, so "Tax (x%)" still matches the tax amount shown."""
    if len(set(line_rates)) == 1:
        return line_rates[0]
    if base_price == 0:
        return 0.0
    return round(tax_amount / base_price * 100, 2)


def _paise(rupees: float) -> int:
    """Rupees (already 2dp) to whole paise, rounding half up — via Decimal
    so float representation error can't shift it by one."""
    return int((Decimal(str(rupees)) * 100).to_integral_value(rounding=ROUND_HALF_UP))

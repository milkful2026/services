"""The price breakdown ("bill") saved on an order when it is priced.

A minimal subset of MA-159's bill snapshot: the totals and each line's
unit price and tax, captured from Pricing's quote at creation and never
changed afterwards (prices and tax rates change; the order must show what
was actually charged). No CGST/SGST/IGST split or billing address yet.

Shape (paise ints, MA-159 FR-6 field names):

    {
      "itemTotalPaise": 13500, "deliveryFeePaise": 2000, "taxPaise": 675,
      "discountPaise": 0, "grandTotalPaise": 16175,
      "lines": [{"productId", "quantity", "unitPricePaise", "taxablePaise",
                 "taxRatePercent", "taxPaise", "totalPaise"}, ...]
    }
"""

import logging
from decimal import ROUND_HALF_UP, Decimal

from domain.models import Quote

logger = logging.getLogger(__name__)


def _paise(rupees: float | None) -> int:
    if rupees is None:
        return 0
    return int((Decimal(str(rupees)) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def build_bill(quote: Quote, amount_paise: int) -> dict | None:
    """The bill for an order charged `amount_paise` from `quote`, or None
    when the parts don't add up to that amount. A bill that disagrees with
    the charge would be worse than none, so it is dropped (and logged);
    the order itself is never blocked."""
    item_total = _paise(quote.base_price)
    delivery_fee = _paise(quote.delivery_fee)
    tax = _paise(quote.tax_amount)
    discount = _paise(quote.discount_amount)
    if item_total + delivery_fee + tax - discount != amount_paise:
        logger.error(
            "order.bill.mismatch",
            extra={
                "itemTotalPaise": item_total,
                "deliveryFeePaise": delivery_fee,
                "taxPaise": tax,
                "discountPaise": discount,
                "amountPaise": amount_paise,
            },
        )
        return None
    lines = [
        {
            "productId": line.product_id,
            "quantity": line.quantity,
            "unitPricePaise": line.unit_price_paise,
            "taxablePaise": line.taxable_paise,
            "taxRatePercent": line.tax_rate_percent,
            "taxPaise": line.tax_paise,
            "totalPaise": line.total_paise,
        }
        for line in quote.lines
    ]
    # Lines are only kept when they agree with the totals.
    if lines and (
        sum(line["taxablePaise"] for line in lines) != item_total
        or sum(line["taxPaise"] for line in lines) != tax
    ):
        logger.error("order.bill.lines_mismatch", extra={"amountPaise": amount_paise})
        lines = []
    return {
        "itemTotalPaise": item_total,
        "deliveryFeePaise": delivery_fee,
        "taxPaise": tax,
        "discountPaise": discount,
        "grandTotalPaise": amount_paise,
        "lines": lines,
    }

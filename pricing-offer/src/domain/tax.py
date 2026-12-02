"""MA-158 — GST maths in integer paise. Pure functions only.

Every amount is an `int` number of paise; ratio steps go through `Decimal`
with ROUND_HALF_UP so no float rounding error can reach an invoice.

- Product lines are tax-*exclusive*: catalog `price` is the pre-tax unit
  price and GST is added on top (FR-3).
- The delivery fee is tax-*inclusive*: the configured fee is what the
  customer pays, and its GST is backed out of it (FR-4).
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from domain.models import SupplyType

_HUNDRED = Decimal(100)


def _round(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def rupees_to_paise(rupees: float | int | Decimal) -> int:
    # str() first so 19.995 is the decimal the caller wrote, not its float
    # approximation (19.99499...).
    return _round(Decimal(str(rupees)) * _HUNDRED)


def split(tax_paise: int, supply_type: SupplyType) -> tuple[int, int, int]:
    """(cgst, sgst, igst). Intra-state halves the tax; the odd paisa goes to SGST."""
    if supply_type == SupplyType.INTER_STATE:
        return 0, 0, tax_paise
    cgst = tax_paise // 2
    return cgst, tax_paise - cgst, 0


@dataclass(frozen=True)
class TaxedAmount:
    taxable_paise: int
    cgst_paise: int
    sgst_paise: int
    igst_paise: int

    @property
    def tax_paise(self) -> int:
        return self.cgst_paise + self.sgst_paise + self.igst_paise

    @property
    def total_paise(self) -> int:
        return self.taxable_paise + self.tax_paise


def exclusive_line(
    unit_price_paise: int,
    quantity: int,
    discount_paise: int,
    tax_rate: Decimal,
    supply_type: SupplyType,
) -> TaxedAmount:
    taxable = unit_price_paise * quantity - discount_paise
    tax = _round(Decimal(taxable) * tax_rate / _HUNDRED)
    return TaxedAmount(taxable, *split(tax, supply_type))


def inclusive_fee(gross_paise: int, tax_rate: Decimal, supply_type: SupplyType) -> TaxedAmount:
    taxable = _round(Decimal(gross_paise) * _HUNDRED / (_HUNDRED + tax_rate))
    return TaxedAmount(taxable, *split(gross_paise - taxable, supply_type))

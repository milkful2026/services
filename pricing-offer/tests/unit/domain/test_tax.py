"""MA-158 — paise-exact GST maths (FR-3/FR-4)."""

from decimal import Decimal

import pytest

from domain.models import SupplyType
from domain.tax import exclusive_line, inclusive_fee, rupees_to_paise, split


@pytest.mark.parametrize(
    ("rupees", "paise"),
    [(68, 6800), (68.0, 6800), (0.005, 1), (0.004, 0), (19.995, 2000), (12.345, 1235)],
)
def test_rupees_to_paise_rounds_half_up(rupees, paise):
    assert rupees_to_paise(rupees) == paise


def test_split_intra_state_gives_the_odd_paisa_to_sgst():
    assert split(225, SupplyType.INTRA_STATE) == (112, 113, 0)
    assert split(224, SupplyType.INTRA_STATE) == (112, 112, 0)
    assert split(0, SupplyType.INTRA_STATE) == (0, 0, 0)


def test_split_inter_state_is_all_igst():
    assert split(225, SupplyType.INTER_STATE) == (0, 0, 225)


def test_exclusive_line_adds_tax_on_top_of_the_taxable_value():
    line = exclusive_line(unit_price_paise=4500, quantity=1, discount_paise=0,
                          tax_rate=Decimal("5"), supply_type=SupplyType.INTRA_STATE)
    assert line.taxable_paise == 4500
    assert (line.cgst_paise, line.sgst_paise, line.igst_paise) == (112, 113, 0)
    assert line.total_paise == 4725


def test_exclusive_line_at_zero_rate_has_no_tax():
    line = exclusive_line(unit_price_paise=6800, quantity=2, discount_paise=0,
                          tax_rate=Decimal("0"), supply_type=SupplyType.INTRA_STATE)
    assert line.taxable_paise == 13600
    assert line.tax_paise == 0
    assert line.total_paise == 13600


def test_exclusive_line_rounds_tax_half_up():
    # 3333 * 5% = 166.65 -> 167
    line = exclusive_line(unit_price_paise=3333, quantity=1, discount_paise=0,
                          tax_rate=Decimal("5"), supply_type=SupplyType.INTER_STATE)
    assert line.tax_paise == 167
    assert line.igst_paise == 167


def test_exclusive_line_taxes_the_discounted_value():
    line = exclusive_line(unit_price_paise=10000, quantity=1, discount_paise=1000,
                          tax_rate=Decimal("5"), supply_type=SupplyType.INTER_STATE)
    assert line.taxable_paise == 9000
    assert line.tax_paise == 450


def test_inclusive_fee_backs_tax_out_of_the_gross():
    fee = inclusive_fee(gross_paise=2000, tax_rate=Decimal("18"), supply_type=SupplyType.INTRA_STATE)
    assert fee.taxable_paise == 1695
    assert (fee.cgst_paise, fee.sgst_paise, fee.igst_paise) == (152, 153, 0)
    assert fee.taxable_paise + fee.cgst_paise + fee.sgst_paise + fee.igst_paise == 2000


def test_inclusive_fee_of_zero_is_all_zero():
    fee = inclusive_fee(gross_paise=0, tax_rate=Decimal("18"), supply_type=SupplyType.INTER_STATE)
    assert (fee.taxable_paise, fee.igst_paise) == (0, 0)

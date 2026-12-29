from domain.bill import build_bill
from domain.models import Quote, QuoteLine


def _quote(lines=None, **overrides) -> Quote:
    values = dict(
        base_price=135.0, tax_amount=6.75, tax_rate=5.0, delivery_fee=20.0, net_payable=161.75
    )
    values.update(overrides)
    return Quote(**values, lines=lines or [])


def _line(product_id, quantity, unit, rate):
    taxable = unit * quantity
    tax = round(taxable * rate / 100)
    return QuoteLine(product_id, quantity, unit, taxable, rate, tax, taxable + tax)


def test_bill_holds_the_totals_and_each_line_in_paise():
    lines = [_line("malai-paneer", 1, 9000, 5.0), _line("set-curd", 1, 4500, 5.0)]

    bill = build_bill(_quote(lines), 16175)

    assert bill["itemTotalPaise"] == 13500
    assert bill["deliveryFeePaise"] == 2000
    assert bill["taxPaise"] == 675
    assert bill["discountPaise"] == 0
    assert bill["grandTotalPaise"] == 16175
    assert bill["lines"][0] == {
        "productId": "malai-paneer",
        "quantity": 1,
        "unitPricePaise": 9000,
        "taxablePaise": 9000,
        "taxRatePercent": 5.0,
        "taxPaise": 450,
        "totalPaise": 9450,
    }


def test_no_bill_when_the_parts_do_not_add_up_to_the_charge():
    assert build_bill(_quote(), 99999) is None


def test_lines_are_dropped_when_they_disagree_with_the_totals():
    lines = [_line("malai-paneer", 1, 9000, 5.0)]  # 9000 != item total 13500

    bill = build_bill(_quote(lines), 16175)

    assert bill["itemTotalPaise"] == 13500
    assert bill["lines"] == []


def test_a_quote_without_lines_still_gets_its_totals():
    bill = build_bill(_quote(), 16175)

    assert bill["lines"] == []
    assert bill["grandTotalPaise"] == 16175

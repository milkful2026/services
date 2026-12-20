"""Response envelope + serialization helpers. Fixed envelope shape per
services/README.md §5 — identical to every other service's own
`{requestId, status, data}` shape."""

from typing import Any

from shared.handlers.dto import error_envelope, success_envelope  # noqa: F401

from domain.models import FeeLine, Quote, QuoteLine


def serialize_quote(quote: Quote) -> dict[str, Any]:
    # The first eight keys match lib/features/cart/models/quote.dart's
    # Quote.fromJson exactly. discountAmount/appliedOfferId are always null
    # in this build — no Offers system exists (see README's "Scope"
    # section), and the mobile client already treats both as optional.
    # Everything after them is MA-158's additive breakdown (FR-6), which the
    # app ignores and Order Service (MA-159) snapshots.
    return {
        "basePrice": quote.base_price,
        "taxAmount": quote.tax_amount,
        "taxRate": quote.tax_rate,
        "deliveryFee": quote.delivery_fee,
        "netPayable": quote.net_payable,
        "monthlyEstimate": quote.monthly_estimate,
        "discountAmount": None,
        "appliedOfferId": None,
        "netPayablePaise": quote.net_payable_paise,
        "supplyType": quote.supply_type.value if quote.supply_type else None,
        "placeOfSupplyState": quote.place_of_supply_state,
        "lines": [_serialize_line(line) for line in quote.lines],
        "deliveryFeeLine": _serialize_fee_line(quote.fee_line) if quote.fee_line else None,
    }


def _serialize_line(line: QuoteLine) -> dict[str, Any]:
    return {
        "productId": line.product_id,
        "productName": line.product_name,
        "hsnCode": line.hsn_code,
        "quantity": line.quantity,
        "unitPricePaise": line.unit_price_paise,
        "discountPaise": line.discount_paise,
        "taxablePaise": line.taxable_paise,
        "taxRatePercent": float(line.tax_rate),
        "cgstPaise": line.cgst_paise,
        "sgstPaise": line.sgst_paise,
        "igstPaise": line.igst_paise,
        "totalPaise": line.total_paise,
    }


def _serialize_fee_line(fee: FeeLine) -> dict[str, Any]:
    return {
        "sacCode": fee.sac_code,
        "grossPaise": fee.gross_paise,
        "taxablePaise": fee.taxable_paise,
        "taxRatePercent": float(fee.tax_rate),
        "cgstPaise": fee.cgst_paise,
        "sgstPaise": fee.sgst_paise,
        "igstPaise": fee.igst_paise,
    }

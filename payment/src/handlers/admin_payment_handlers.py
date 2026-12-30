"""Admin portal Transactions > Payments tab: GET /admin/payments and GET
/admin/payments/{id}. Needs the portal's "transactions" page (see
shared/handlers/admin_auth.py)."""

from datetime import date

from fastapi import APIRouter, Depends, Query
from shared.handlers.admin_auth import require_admin_page

from domain.payment_service import PaymentService
from handlers.dependencies import get_payment_service
from handlers.dto import success_envelope

router = APIRouter(prefix="/admin/payments", tags=["admin-payments"])
_transactions_page = require_admin_page("transactions")


@router.get("")
def list_payments(
    status: str | None = Query(default=None),
    purpose: str | None = Query(default=None),
    userId: str | None = Query(default=None),  # noqa: N803 — wire contract casing
    dateFrom: date | None = Query(default=None, alias="from"),  # noqa: N803
    dateTo: date | None = Query(default=None, alias="to"),  # noqa: N803
    page: int = Query(default=1),
    pageSize: int = Query(default=20),  # noqa: N803
    sortBy: str = Query(default="createdAt"),  # noqa: N803
    sortDir: str = Query(default="desc"),  # noqa: N803
    _admin: dict = Depends(_transactions_page),
    service: PaymentService = Depends(get_payment_service),
):
    return success_envelope(
        service.admin_list(
            status=status,
            purpose=purpose,
            user_id=userId,
            date_from=dateFrom,
            date_to=dateTo,
            page=page,
            page_size=pageSize,
            sort_by=sortBy,
            sort_dir=sortDir,
        )
    )


@router.get("/{payment_id}")
def get_payment(
    payment_id: str,
    _admin: dict = Depends(_transactions_page),
    service: PaymentService = Depends(get_payment_service),
):
    return success_envelope(service.admin_get(payment_id))

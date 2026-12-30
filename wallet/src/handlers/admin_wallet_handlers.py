"""Admin portal Transactions > Wallet tab: GET /admin/wallet/transactions.
Needs the portal's "transactions" page (see shared/handlers/admin_auth.py)."""

from datetime import date

from fastapi import APIRouter, Depends, Query
from shared.handlers.admin_auth import require_admin_page

from domain.wallet_service import WalletService
from handlers.dependencies import get_wallet_service
from handlers.dto import success_envelope

router = APIRouter(prefix="/admin/wallet", tags=["admin-wallet"])


@router.get("/transactions")
def list_transactions(
    types: str | None = Query(default=None),
    userId: str | None = Query(default=None),  # noqa: N803 — wire contract casing
    dateFrom: date | None = Query(default=None, alias="from"),  # noqa: N803
    dateTo: date | None = Query(default=None, alias="to"),  # noqa: N803
    page: int = Query(default=1),
    pageSize: int = Query(default=20),  # noqa: N803
    sortBy: str = Query(default="createdAt"),  # noqa: N803
    sortDir: str = Query(default="desc"),  # noqa: N803
    _admin: dict = Depends(require_admin_page("transactions")),
    service: WalletService = Depends(get_wallet_service),
):
    return success_envelope(
        service.admin_list_transactions(
            types=types,
            user_id=userId,
            date_from=dateFrom,
            date_to=dateTo,
            page=page,
            page_size=pageSize,
            sort_by=sortBy,
            sort_dir=sortDir,
        )
    )

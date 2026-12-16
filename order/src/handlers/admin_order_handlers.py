"""Admin portal Orders page: GET /admin/orders, GET
/admin/orders/{id}, POST /admin/orders/{id}/cancel. Every route needs
the portal's "orders" page (see shared/handlers/admin_auth.py).

MA-163 offline sales: record (POST /admin/orders/offline) and mark paid are
open to the Orders page; edit, cancel and mark unpaid also need the SuperAdmin
role (D6), checked here so the portal can't be bypassed."""

import uuid
from datetime import UTC, date, datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from shared.handlers.admin_auth import require_admin_page, require_super_admin

from domain.offline_sale_service import OfflineSaleService
from domain.order_service import OrderService
from handlers.dependencies import get_offline_sale_service, get_order_service
from handlers.dto import success_envelope

router = APIRouter(prefix="/admin/orders", tags=["admin-orders"])
_orders_page = require_admin_page("orders")
_super_admin = require_super_admin("orders")


class AdminCancelRequest(BaseModel):
    # Untyped on purpose: the service validates it (400, not FastAPI's 422).
    reason: Any = None


@router.get("")
def list_orders(
    status: str | None = Query(default=None),
    source: str | None = Query(default=None),
    userId: str | None = Query(default=None),  # noqa: N803 — wire contract casing
    orderId: str | None = Query(default=None),  # noqa: N803
    deliveryFrom: date | None = Query(default=None),  # noqa: N803
    deliveryTo: date | None = Query(default=None),  # noqa: N803
    page: int = Query(default=1),
    pageSize: int = Query(default=20),  # noqa: N803
    excludeSource: str | None = Query(default=None),  # noqa: N803 — MA-163
    paymentStatus: str | None = Query(default=None),  # noqa: N803 — MA-163 FR-10
    _admin: dict = Depends(_orders_page),
    service: OrderService = Depends(get_order_service),
):
    return success_envelope(
        service.admin_list(
            status=status,
            source=source,
            user_id=userId,
            order_id=orderId,
            delivery_from=deliveryFrom,
            delivery_to=deliveryTo,
            page=page,
            page_size=pageSize,
            exclude_source=excludeSource,
            payment_status=paymentStatus,
        )
    )


# --- MA-163: offline sales -------------------------------------------------------
# Bodies are plain dicts: the service validates them (400 VALIDATION_ERROR with
# details.reason), not FastAPI (422).


def _body(body: object) -> dict:
    return body if isinstance(body, dict) else {}


@router.post("/offline")
def record_offline_sale(
    body: Any = Body(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    admin: dict = Depends(_orders_page),
    service: OfflineSaleService = Depends(get_offline_sale_service),
):
    detail, created = service.record(
        admin["adminId"], idempotency_key, _body(body), datetime.now(UTC)
    )
    return JSONResponse(status_code=201 if created else 200, content=success_envelope(detail))


@router.put("/{order_id}/offline")
def edit_offline_sale(
    order_id: str,
    body: Any = Body(default=None),
    admin: dict = Depends(_super_admin),
    service: OfflineSaleService = Depends(get_offline_sale_service),
):
    return success_envelope(service.edit(order_id, admin["adminId"], _body(body), datetime.now(UTC)))


@router.post("/{order_id}/offline/cancel")
def cancel_offline_sale(
    order_id: str,
    body: Any = Body(default=None),
    admin: dict = Depends(_super_admin),
    service: OfflineSaleService = Depends(get_offline_sale_service),
):
    return success_envelope(
        service.cancel(order_id, admin["adminId"], _body(body), datetime.now(UTC))
    )


@router.post("/{order_id}/offline/mark-paid")
def mark_offline_sale_paid(
    order_id: str,
    body: Any = Body(default=None),
    admin: dict = Depends(_orders_page),
    service: OfflineSaleService = Depends(get_offline_sale_service),
):
    return success_envelope(
        service.mark_paid(order_id, admin["adminId"], _body(body), datetime.now(UTC))
    )


@router.post("/{order_id}/offline/mark-unpaid")
def mark_offline_sale_unpaid(
    order_id: str,
    body: Any = Body(default=None),
    admin: dict = Depends(_super_admin),
    service: OfflineSaleService = Depends(get_offline_sale_service),
):
    return success_envelope(
        service.mark_unpaid(order_id, admin["adminId"], _body(body), datetime.now(UTC))
    )


@router.get("/{order_id}")
def get_order(
    order_id: str,
    _admin: dict = Depends(_orders_page),
    service: OrderService = Depends(get_order_service),
):
    return success_envelope(service.admin_get(order_id))


@router.post("/{order_id}/cancel")
def cancel_order(
    order_id: str,
    body: AdminCancelRequest | None = None,
    request_id: str | None = Header(default=None, alias="x-request-id"),
    admin: dict = Depends(_orders_page),
    service: OrderService = Depends(get_order_service),
):
    return success_envelope(
        service.admin_cancel(
            order_id,
            admin["adminId"],
            body.reason if body else None,
            datetime.now(UTC),
            request_id or str(uuid.uuid4()),
        )
    )

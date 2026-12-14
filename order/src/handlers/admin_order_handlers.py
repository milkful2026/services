"""Admin portal Orders page: GET /admin/orders, GET
/admin/orders/{id}, POST /admin/orders/{id}/cancel. Every route needs
the portal's "orders" page (see shared/handlers/admin_auth.py)."""

import uuid
from datetime import UTC, date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel
from shared.handlers.admin_auth import require_admin_page

from domain.order_service import OrderService
from handlers.dependencies import get_order_service
from handlers.dto import success_envelope

router = APIRouter(prefix="/admin/orders", tags=["admin-orders"])
_orders_page = require_admin_page("orders")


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
        )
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

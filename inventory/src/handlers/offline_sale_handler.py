"""POST/DELETE /v1/inventory/offline-sales/{orderRef}/revisions/{revision}
(MA-164). Internal, service-to-service: called only by the Order Service
when an admin records, edits or cancels an offline B2B sale (MA-162).

Same exposure as /v1/inventory/reserve (see inventory_handler.py's
docstring): never routed through the public or admin API Gateway, so there
is no authorizer dependency here.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from domain.exceptions import ValidationError
from domain.inventory_stock_service import InventoryStockService
from handlers.dependencies import get_inventory_stock_service
from handlers.dto import (
    OfflineMovementRequest,
    OfflineReversalRequest,
    serialize_offline_movement,
    serialize_offline_reversal,
    success_envelope,
)

router = APIRouter(prefix="/v1", tags=["inventory-offline-sales"])


def _revision(raw: str) -> int:
    if not raw.isdigit():
        raise ValidationError("revision must be a whole number", {"reason": "INVALID_REVISION"})
    return int(raw)


@router.post("/inventory/offline-sales/{order_ref}/revisions/{revision}")
def apply_offline_movement(
    order_ref: str,
    revision: str,
    body: OfflineMovementRequest,
    service: InventoryStockService = Depends(get_inventory_stock_service),
):
    result = service.apply_offline_movement(
        order_ref, _revision(revision), body.kind, body.actorAdminId, body.lines
    )
    return success_envelope(serialize_offline_movement(result))


@router.delete("/inventory/offline-sales/{order_ref}/revisions/{revision}")
def reverse_offline_movement(
    order_ref: str,
    revision: str,
    body: OfflineReversalRequest | None = None,
    service: InventoryStockService = Depends(get_inventory_stock_service),
):
    actor = body.actorAdminId if body is not None else None
    result = service.reverse_offline_movement(order_ref, _revision(revision), actor)
    return success_envelope(serialize_offline_reversal(result))

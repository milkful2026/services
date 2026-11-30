"""SQS consumer for `OrderCancelled` (MA-118 FR-5) — same background-
thread SQS pattern and envelope convention as
adapters/zone_update_consumer.py: `{"payload": {...}, "correlationId": ...}`.

No real producer exists yet (Order Service, MA-97, not built) — this
consumer is implemented and tested against a fake/moto-published event
now, same documented posture MA-118 §11 Risk 1 already states for this
exact gap.

Payload contract: Order Service's real `OrderCancelled` event
(shared/events/OrderCancelled.schema.json) carries `orderId` at the top
level of the EventBridge `detail` — never under a `payload` key. MA-37
Step 0 fixed this consumer, which originally required
`{"payload": {"orderId": ...}}` and so sent every real cancel to the DLQ.
Accepted shapes, in order (see `_extract_order_cancelled`):
- the bare `detail` (local-dev's rule target unwraps it — bootstrap.py's
  `unwrap_detail=True`): `{"orderId": ..., "correlationId": ...}`;
- the full EventBridge envelope (a rule target with no input
  transformer): `{"detail": {"orderId": ...}, ...}`;
- the legacy `{"payload": {"orderId": ...}}` shape, kept so any message
  already queued in that shape still drains. Releases
every reservation still RESERVED for that `orderId` across every product
it touched (InventoryStockService.handle_order_cancelled), the same
effect as an explicit POST /inventory/release per product — idempotent
against redelivery (an order with nothing left to release is a no-op,
not an error).
"""

import json
import logging

import boto3
from botocore.exceptions import ClientError

from domain.exceptions import InventoryError
from domain.inventory_stock_service import InventoryStockService

logger = logging.getLogger(__name__)


class OrderCancelledConsumer:
    def __init__(
        self,
        queue_url: str,
        stock_service: InventoryStockService,
        region_name: str,
        correlation_id: str = "",
    ) -> None:
        self._sqs = boto3.client("sqs", region_name=region_name)
        self._queue_url = queue_url
        self._stock_service = stock_service
        self._correlation_id = correlation_id

    def poll_once(self, max_messages: int = 10, wait_time_seconds: int = 10) -> int:
        try:
            response = self._sqs.receive_message(
                QueueUrl=self._queue_url,
                MaxNumberOfMessages=max_messages,
                WaitTimeSeconds=wait_time_seconds,
            )
        except ClientError as exc:
            logger.error(
                "order_cancelled_consumer.receive_message failed",
                extra={"correlationId": self._correlation_id, "error": str(exc)},
            )
            return 0

        messages = response.get("Messages", [])
        for message in messages:
            self._process_message(message)
        return len(messages)

    def run_forever(self) -> None:
        while True:
            self.poll_once()

    def _process_message(self, message: dict) -> None:
        correlation_id = self._correlation_id
        try:
            body = json.loads(message["Body"])
            correlation_id = _correlation_id_of(body) or self._correlation_id
            order_id = _order_id_of(body)
            if not isinstance(order_id, str) or not order_id:
                raise TypeError(f"orderId must be a non-empty string, got {order_id!r}")
            self._stock_service.handle_order_cancelled(order_id)
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            logger.error(
                "order_cancelled_consumer failed to process message — left for retry/DLQ",
                extra={
                    "correlationId": correlation_id,
                    "messageId": message.get("MessageId"),
                    "error": str(exc),
                },
            )
            return
        except InventoryError as exc:
            # Transient (e.g. DB blip) — left in-queue for SQS's own
            # redelivery/DLQ rather than killing run_forever's thread.
            logger.error(
                "order_cancelled_consumer failed to release reservations — left for retry/DLQ",
                extra={
                    "correlationId": correlation_id,
                    "messageId": message.get("MessageId"),
                    "error": str(exc),
                },
            )
            return

        try:
            self._sqs.delete_message(
                QueueUrl=self._queue_url, ReceiptHandle=message["ReceiptHandle"]
            )
        except ClientError as exc:
            logger.error(
                "order_cancelled_consumer.delete_message failed",
                extra={"correlationId": correlation_id, "error": str(exc)},
            )


def _event_body(body: object) -> dict:
    """The dict that carries `orderId` in any accepted shape (module
    docstring): the `detail` or legacy `payload` wrapper if present, else
    the body itself (bare, unwrapped detail)."""
    if not isinstance(body, dict):
        raise TypeError(f"message body must be a JSON object, got {type(body).__name__}")
    for key in ("detail", "payload"):
        nested = body.get(key)
        if isinstance(nested, dict):
            return nested
    return body


def _correlation_id_of(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    inner = _event_body(body)
    return inner.get("correlationId") or body.get("correlationId")


def _order_id_of(body: object) -> object:
    """Raises KeyError/TypeError when there's no orderId — the caller
    leaves such a message for retry/DLQ."""
    return _event_body(body)["orderId"]

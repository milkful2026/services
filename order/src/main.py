"""Container entrypoint. Runs the order-events SQS consumer in a
background thread and the FastAPI app (uvicorn) in the main thread —
mirrors wallet's single-deployable-does-both structure."""

import logging
import os
import threading
from pathlib import Path


def _load_local_env_file() -> None:
    # Local dev only. Must run before `from handlers.app import app`
    # (that import triggers the CORS-toggle env read at import time).
    # ENV_LOCAL_PATH lets the containerized version read .env.local from
    # a shared docker volume written by the local-dev "bootstrap" service.
    path = Path(
        os.environ.get("ENV_LOCAL_PATH", str(Path(__file__).resolve().parents[1] / ".env.local"))
    )
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


_load_local_env_file()

import uvicorn  # noqa: E402

from adapters.order_events_consumer import OrderEventsConsumer  # noqa: E402
from config.env import get_settings  # noqa: E402
from handlers import sweep  # noqa: E402
from handlers.app import app  # noqa: E402
from handlers.dependencies import get_feature_flags, get_order_service  # noqa: E402
from handlers.health import consumer_health, sweep_health  # noqa: E402

logger = logging.getLogger(__name__)


def _run_consumer() -> None:
    try:
        settings = get_settings()
        if not settings.events_queue_url:
            logger.warning("ORDER_EVENTS_QUEUE_URL unset — consumer thread not started")
            return
        consumer = OrderEventsConsumer(
            queue_url=settings.events_queue_url,
            order_service=get_order_service(),
            region_name=settings.aws_region,
        )
        consumer.run_forever()
    except Exception:
        logger.critical("order_events_consumer thread died — no longer consuming order events")
        consumer_health.alive = False
        raise


def _run_sweep() -> None:
    # MA-143 FR-1. run_forever survives per-run errors; reaching here means
    # the thread itself died, so /healthz must say so.
    try:
        sweep.run_forever()
    except Exception:
        logger.critical("order sweep thread died — stuck orders will not be recovered")
        sweep_health.alive = False
        raise


def main() -> None:
    # MA-37: start the Unleash client before serving. Its first fetch
    # blocks (≈13 s of SDK retries when Unleash is down) — paid once here
    # rather than by the first checkout request. It then keeps polling, so
    # an Unleash that comes up later is picked up without a restart.
    get_feature_flags()
    threading.Thread(target=_run_consumer, daemon=True, name="order-events-consumer").start()
    if get_settings().sweep_enabled:
        threading.Thread(target=_run_sweep, daemon=True, name="order-sweep").start()
    else:
        logger.warning("ORDER_SWEEP_ENABLED=false — sweep thread not started")
    uvicorn.run(app, host="0.0.0.0", port=8009)  # noqa: S104 — Fargate task, not exposed directly


if __name__ == "__main__":
    main()

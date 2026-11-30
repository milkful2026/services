"""Gives every seeded catalog product real, sellable stock in the local
Inventory database (MA-37 Step 0) — the "goods receipt" half that
seed_inventory_stock.py's docstring always pointed at but that never
existed, so every local `stock` row sat at on_hand=0 and any stock
reservation would have failed.

Direct SQL, like seed_inventory_zones.py / seed_catalog_products.py: the
real write path (`POST /v1/inventory/receive`) needs the inventory
container running and an Ops-role admin token, and this runs from the
one-shot bootstrap container *before* any service starts. It writes the
same three rows `receive` does — a `stock_batches` row, the `stock.on_hand`
increase, and an `inventory_audit_log` entry (admin `local-dev-seed`) —
so the data is indistinguishable from a real goods receipt.

Idempotent top-up, safe to run on every `docker compose up`: a product
whose *sellable* stock (unexpired, already-available batches, minus what's
reserved) is below its floor gets one new batch bringing it back to its
target; anything at or above the floor is left alone. Batches expire
LOCAL_SHELF_DAYS out — longer than real milk lasts, so a stack left
running for a few days doesn't quietly go out of stock.

Run after apply_migrations.py (the bootstrap container does this):

    python seed_inventory_batches.py
"""

import uuid
from datetime import date, datetime, timedelta, timezone

from _catalog_seed_data import PRODUCTS
from _db import connect, run_guarded

DB_NAME = "milkful_inventory"
ADMIN_ID = "local-dev-seed"
LOCAL_SHELF_DAYS = 30

DEFAULT_TARGET = 100
DEFAULT_FLOOR = 20
# Deliberately scarce, so the out-of-stock path (MA-37) can be exercised
# locally without editing data by hand: order 5 spinach, then a 6th fails.
OVERRIDES = {"spinach": {"target": 5, "floor": 1}}

_IST = timezone(timedelta(hours=5, minutes=30))


def _today() -> date:
    return datetime.now(_IST).date()


def _sellable(cur, product_id: str, today: date) -> int:
    cur.execute(
        """
        SELECT COALESCE(SUM(quantity), 0) FROM stock_batches
        WHERE product_id = %s AND quantity > 0
          AND (expiry_date IS NULL OR expiry_date >= %s)
          AND (available_from IS NULL OR available_from <= %s)
        """,
        (product_id, today, today),
    )
    in_batches = int(cur.fetchone()[0])
    cur.execute("SELECT reserved FROM stock WHERE product_id = %s", (product_id,))
    reserved = int(cur.fetchone()[0])
    return max(in_batches - reserved, 0)


def main() -> None:
    today = _today()
    expiry = today + timedelta(days=LOCAL_SHELF_DAYS)
    conn = connect(DB_NAME)
    try:
        with conn, conn.cursor() as cur:
            for product in PRODUCTS:
                product_id = product["id"]
                limits = OVERRIDES.get(product_id, {})
                target = limits.get("target", DEFAULT_TARGET)
                floor = limits.get("floor", DEFAULT_FLOOR)

                cur.execute(
                    """
                    INSERT INTO stock (product_id, on_hand, reserved)
                    VALUES (%s, 0, 0)
                    ON CONFLICT (product_id) DO NOTHING
                    """,
                    (product_id,),
                )
                # Same lock a real receive takes.
                cur.execute(
                    "SELECT on_hand FROM stock WHERE product_id = %s FOR UPDATE", (product_id,)
                )
                on_hand = int(cur.fetchone()[0])
                sellable = _sellable(cur, product_id, today)
                if sellable >= floor:
                    print(f"[inventory] {product_id}: {sellable} sellable - ok")
                    continue

                quantity = target - sellable
                cur.execute(
                    """
                    INSERT INTO stock_batches (id, product_id, quantity, expiry_date, available_from)
                    VALUES (%s, %s, %s, %s, NULL)
                    """,
                    (str(uuid.uuid4()), product_id, quantity, expiry),
                )
                cur.execute(
                    "UPDATE stock SET on_hand = %s, updated_at = now() WHERE product_id = %s",
                    (on_hand + quantity, product_id),
                )
                cur.execute(
                    """
                    INSERT INTO inventory_audit_log (
                        id, product_id, admin_id, previous_quantity, new_quantity,
                        adjustment, reason
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        str(uuid.uuid4()),
                        product_id,
                        ADMIN_ID,
                        on_hand,
                        on_hand + quantity,
                        quantity,
                        "goods_receipt: local-dev seed",
                    ),
                )
                print(
                    f"[inventory] {product_id}: received {quantity} "
                    f"(sellable {sellable} -> {target}, expires {expiry})"
                )
    finally:
        conn.close()


if __name__ == "__main__":
    run_guarded(main)

-- MA-37: inventory stock reservation. Applies on top of 0004_customer_cancel.sql.
-- The SQLAlchemy Core tables in src/adapters/order_repository.py must
-- stay column-for-column compatible with this.
--
-- stock_state is set only when checkout reserved the order's stock in
-- Inventory (the `ma-37-inventory-integration` feature flag was on):
-- RESERVED until the delivery cut-off, then COMMITTED by the sweep;
-- RELEASED when the checkout failed and the reservation was handed back.
-- NULL on every other order (all existing rows), which the sweep ignores.

ALTER TABLE orders ADD COLUMN stock_state TEXT
    CHECK (stock_state IN ('RESERVED', 'COMMITTED', 'RELEASED'));

-- The sweep's commit pass only ever reads the RESERVED few.
CREATE INDEX orders_stock_reserved
    ON orders (delivery_date) WHERE stock_state = 'RESERVED';

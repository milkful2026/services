-- Per-product selling switch, set from the portal's Inventory page.
--
-- When selling_enabled is FALSE the product is treated exactly like zero
-- stock: `available` reads as 0, its stock state is OUT_OF_STOCK, checkout
-- reservations are refused, and the StockChanged event tells Catalog (and
-- so the mobile app) it is out of stock. on_hand and reserved are left
-- untouched, so turning selling back on restores the real availability.
-- Existing products default to on.

ALTER TABLE stock ADD COLUMN selling_enabled BOOLEAN NOT NULL DEFAULT TRUE;

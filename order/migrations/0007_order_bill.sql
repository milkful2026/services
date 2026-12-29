-- Price breakdown saved on each order when it is priced (checkout and
-- subscription deliveries): item total, delivery fee, tax, discount, grand
-- total and each line's unit price and tax, in paise. Written once at
-- insert, never updated. NULL for orders created before this, offline
-- sales, and orders recorded before a price existed.
--
-- A minimal subset of MA-159's bill snapshot (no CGST/SGST/IGST split or
-- billing address); MA-159 can move these into typed columns later.

ALTER TABLE orders ADD COLUMN bill JSONB;

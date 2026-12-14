-- Admin cancel from the portal's Orders page. Applies on top of
-- 0004_customer_cancel.sql. An admin cancel sets status CANCELLED with
-- failure_reason ADMIN_CANCELLED (free text, no constraint change) and the
-- same refund_state flow as a customer cancel, plus who cancelled it and
-- their note. cancel_reason (the customer's own reason) stays NULL.
ALTER TABLE orders ADD COLUMN cancelled_by_admin_id VARCHAR(64);
ALTER TABLE orders ADD COLUMN admin_cancel_note     TEXT;

-- The admin Orders list: newest first, optionally by status.
CREATE INDEX orders_status_seq_idx ON orders (status, seq DESC);

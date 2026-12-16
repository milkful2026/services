-- MA-164: offline sale stock movements. One row per (order, revision) of
-- an offline B2B sale recorded in the admin portal (MA-162). Order calls
-- POST /v1/inventory/offline-sales/{orderRef}/revisions/{revision} to
-- apply a movement and DELETE on the same path to reverse it (compensation).
--
-- `lines` keeps, per product, the signed delta and the batches it drew
-- from or returned to: [{productId, delta, batches: [{batchId, quantity}]}],
-- batch quantity signed like delta (negative = drawn out of the batch).
-- batchId is null for the part of a take-out no available-now batch could
-- cover (on_hand/batch drift). Returns put stock back into exactly these
-- batches, newest draw first, and a reversal undoes them exactly.
--
-- Audit rows for these movements go to inventory_audit_log with reason
-- prefixes offline_sale / offline_sale_edit / offline_sale_cancel /
-- offline_sale_reversal (same reason-prefix convention as goods_receipt).
CREATE TABLE offline_sale_movements (
    order_ref       VARCHAR(64) NOT NULL,
    revision        INTEGER     NOT NULL CHECK (revision >= 1),
    kind            VARCHAR(8)  NOT NULL CHECK (kind IN ('SALE', 'EDIT', 'CANCEL')),
    actor_admin_id  VARCHAR(64) NOT NULL,
    lines           JSONB       NOT NULL,
    -- sha256 of the canonical request (kind + lines sorted by product), FR-4
    request_hash    CHAR(64)    NOT NULL,
    applied_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    reversed_at     TIMESTAMPTZ,
    PRIMARY KEY (order_ref, revision)
);

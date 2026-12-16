-- MA-163 (MA-162): offline sales to B2B customers, recorded by an admin.
--
-- An OFFLINE order is a sale made outside the app (in person, by phone, from
-- the depot). It is stored CONFIRMED, never charged to a wallet, never swept,
-- never published as an event and never shown to the customer in the app.
-- Its totals are before GST (D11): the tax columns MA-159 adds stay NULL.
--
-- Numbered 0006: 0005_admin_cancel is on main. PR #40 (0005_stock_reservation)
-- and MA-159 (0005_bill_snapshot) also claim 0005 and must renumber.

ALTER TABLE orders ADD COLUMN sold_by_admin_id    VARCHAR(64);
ALTER TABLE orders ADD COLUMN entered_by_admin_id VARCHAR(64);
ALTER TABLE orders ADD COLUMN payment_method      VARCHAR(16)
    CONSTRAINT orders_payment_method_check
    CHECK (payment_method IN ('CASH', 'UPI', 'BANK_TRANSFER', 'CHEQUE', 'CREDIT'));
ALTER TABLE orders ADD COLUMN payment_reference   VARCHAR(64);
ALTER TABLE orders ADD COLUMN revision            INTEGER
    CONSTRAINT orders_revision_check CHECK (revision >= 1);
-- D13: a Credit sale starts UNPAID; every other method is PAID.
ALTER TABLE orders ADD COLUMN payment_status      VARCHAR(8)
    CONSTRAINT orders_payment_status_check CHECK (payment_status IN ('PAID', 'UNPAID'));
-- Set only while a Credit sale is marked paid (FR-8).
ALTER TABLE orders ADD COLUMN settled_via         VARCHAR(16)
    CONSTRAINT orders_settled_via_check
    CHECK (settled_via IN ('CASH', 'UPI', 'BANK_TRANSFER', 'CHEQUE'));
ALTER TABLE orders ADD COLUMN settled_reference   VARCHAR(64);
ALTER TABLE orders ADD COLUMN settled_on          DATE;
ALTER TABLE orders ADD COLUMN settled_by_admin_id VARCHAR(64);
ALTER TABLE orders ADD COLUMN settled_at          TIMESTAMPTZ;

ALTER TABLE orders DROP CONSTRAINT orders_source_shape;
ALTER TABLE orders ADD CONSTRAINT orders_source_shape CHECK (
    (source = 'SUBSCRIPTION' AND subscription_id IS NOT NULL
        AND product_id IS NOT NULL AND quantity IS NOT NULL)
 OR (source = 'CHECKOUT' AND checkout_id IS NOT NULL AND subscription_id IS NULL)
 OR (source = 'OFFLINE' AND subscription_id IS NULL AND checkout_id IS NULL
     AND sold_by_admin_id IS NOT NULL AND entered_by_admin_id IS NOT NULL
     AND payment_method IS NOT NULL AND revision IS NOT NULL
     AND payment_status IS NOT NULL)
);

-- MA-159's column, identical definition; whichever story ships first creates it.
ALTER TABLE order_items ADD COLUMN IF NOT EXISTS unit_price_paise BIGINT
    CHECK (unit_price_paise >= 0);

-- One row per change to an offline sale after it was recorded. Revision 1's
-- state is the `before` of the first row, or the order itself if none.
CREATE TABLE offline_sale_changes (
    order_id            VARCHAR(64) NOT NULL REFERENCES orders (id),
    revision            INTEGER     NOT NULL,
    action              VARCHAR(8)  NOT NULL
        CHECK (action IN ('EDIT', 'CANCEL', 'PAID', 'UNPAID')),
    changed_by_admin_id VARCHAR(64) NOT NULL,
    reason              TEXT        NOT NULL,
    before              JSONB       NOT NULL,
    after               JSONB       NOT NULL,
    changed_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (order_id, revision)
);

CREATE INDEX orders_source_seq_idx ON orders (source, seq DESC);
-- Open Credit sales (FR-10).
CREATE INDEX orders_offline_unpaid_idx ON orders (seq DESC)
    WHERE source = 'OFFLINE' AND payment_status = 'UNPAID';

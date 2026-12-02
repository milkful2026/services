-- Profile change history: a snapshot of the old (and new) values every
-- time a customer changes their name, email or addresses from the mobile
-- app. Written in the same transaction as the change itself, so the
-- history can never miss or invent an edit. Admins see it on the
-- portal's customer detail page. The mobile number is not editable, so it
-- never appears here.
--
-- field        'name' | 'email' | 'address'
-- change_type  'UPDATED' | 'ADDED' | 'REMOVED' | 'DEFAULT_CHANGED'
-- old_value / new_value
--   name/email: {"value": <string or null>}
--   address:    the full address snapshot (lines, landmark, city, state,
--               pincode, lat, lng, isDefault); NULL for the side that
--               doesn't exist (old on ADDED, new on REMOVED)

CREATE TABLE user_profile_history (
    id           VARCHAR(36) PRIMARY KEY,
    user_id      VARCHAR(36) NOT NULL REFERENCES users(id),
    field        VARCHAR(16) NOT NULL,
    change_type  VARCHAR(16) NOT NULL,
    address_id   VARCHAR(36),
    old_value    JSONB,
    new_value    JSONB,
    changed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_profile_history_field CHECK (field IN ('name', 'email', 'address')),
    CONSTRAINT ck_profile_history_change_type
        CHECK (change_type IN ('UPDATED', 'ADDED', 'REMOVED', 'DEFAULT_CHANGED'))
);

CREATE INDEX idx_user_profile_history_user_changed ON user_profile_history (user_id, changed_at DESC);

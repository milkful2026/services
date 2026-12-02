-- Role-based page access for admin users.
--
-- Replaces the single, fixed `admin_user.role` column with three tables:
--
--   admin_role       — roles are data now; a SuperAdmin can create them
--                      from the portal. `is_system` marks the built-in
--                      SuperAdmin role, which can't be edited or deleted.
--   admin_user_role  — user <-> role, many-to-many (a user can hold
--                      several roles).
--   admin_role_page  — role <-> page; which portal pages a role opens.
--                      `page_key` values come from the code-side page
--                      catalog (src/domain/admin_models.py ASSIGNABLE_PAGES),
--                      since a page only exists once the portal ships it.
--
-- An admin's access is the union of their roles' pages; SuperAdmin always
-- has every page. Same id convention as 0001 (application-generated UUID
-- text), except the five seeded roles use fixed, readable ids so this
-- migration can backfill without a lookup.

CREATE TABLE admin_role (
    id           VARCHAR(36) PRIMARY KEY,
    name         VARCHAR(50) NOT NULL,
    description  VARCHAR(255),
    is_system    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Role names are unique case-insensitively ("ops" and "Ops" would be
-- indistinguishable in the portal).
CREATE UNIQUE INDEX uq_admin_role_name_lower ON admin_role (lower(name));

CREATE TABLE admin_user_role (
    admin_user_id  VARCHAR(36) NOT NULL REFERENCES admin_user(id) ON DELETE CASCADE,
    role_id        VARCHAR(36) NOT NULL REFERENCES admin_role(id) ON DELETE RESTRICT,
    PRIMARY KEY (admin_user_id, role_id)
);

CREATE INDEX idx_admin_user_role_role_id ON admin_user_role (role_id);

CREATE TABLE admin_role_page (
    role_id   VARCHAR(36) NOT NULL REFERENCES admin_role(id) ON DELETE CASCADE,
    page_key  VARCHAR(64) NOT NULL,
    PRIMARY KEY (role_id, page_key)
);

-- Seed the five roles that existed as fixed values before this migration.
INSERT INTO admin_role (id, name, description, is_system) VALUES
    ('role-superadmin', 'SuperAdmin', 'Full access, including user and role management', TRUE),
    ('role-ops',        'Ops',        'Day-to-day operations',                           FALSE),
    ('role-finance',    'Finance',    NULL,                                              FALSE),
    ('role-support',    'Support',    NULL,                                              FALSE),
    ('role-marketing',  'Marketing',  NULL,                                              FALSE);

-- Preserve today's access exactly: Ops could open Customer Accounts,
-- Inventory and Catalog; Finance/Support/Marketing only the Dashboard.
-- SuperAdmin needs no rows here — it implicitly has every page.
INSERT INTO admin_role_page (role_id, page_key) VALUES
    ('role-ops', 'customer_accounts'),
    ('role-ops', 'inventory'),
    ('role-ops', 'catalog');

-- Backfill every existing admin's single role into the mapping table.
INSERT INTO admin_user_role (admin_user_id, role_id)
SELECT u.id, r.id
FROM admin_user u
JOIN admin_role r ON r.name = u.role;

-- The mapping table is now the only source of truth for roles.
-- (Dropping the column also drops idx_admin_user_role and
-- ck_admin_user_role.)
ALTER TABLE admin_user DROP COLUMN role;

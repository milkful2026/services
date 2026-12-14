-- The portal's new Orders and Transactions pages (page keys "orders" and
-- "transactions" in src/domain/admin_models.py ASSIGNABLE_PAGES). Ops gets
-- both, alongside its existing Customers / Inventory / Catalog; any other
-- role can be given them from the portal's Roles & Access screen.
-- SuperAdmin needs no rows (it implicitly has every page).
INSERT INTO admin_role_page (role_id, page_key) VALUES
    ('role-ops', 'orders'),
    ('role-ops', 'transactions')
ON CONFLICT DO NOTHING;

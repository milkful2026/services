-- Runs once, on first container start, as the postgres superuser.
-- Separate databases per service, mirroring each service's own Aurora
-- cluster in real deployments.
CREATE DATABASE milkful_user;
CREATE DATABASE milkful_inventory;
CREATE DATABASE milkful_catalog;
CREATE DATABASE milkful_wallet;
CREATE DATABASE milkful_payment;
CREATE DATABASE milkful_identity_auth;
CREATE DATABASE milkful_subscription;
CREATE DATABASE milkful_order;
-- MA-37: Unleash feature-flag server's own database (it runs its own migrations).
CREATE DATABASE unleash;

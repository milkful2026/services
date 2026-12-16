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

-- Throwaway database for inventory's Postgres concurrency test; it drops
-- and recreates its tables every run (the test also creates it if missing).
CREATE DATABASE milkful_inventory_test;

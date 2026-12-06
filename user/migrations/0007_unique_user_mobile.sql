-- A mobile number belongs to one customer. The portal's Add Customer
-- (POST /v1/admin/customers) checks this before inserting, but that check
-- and the insert aren't atomic: this index makes a concurrent duplicate
-- fail (register() turns the violation into CUSTOMER_ALREADY_EXISTS).
--
-- Fails if duplicate mobiles already exist: find them first with
--   SELECT mobile, count(*) FROM users GROUP BY mobile HAVING count(*) > 1;
CREATE UNIQUE INDEX uq_users_mobile ON users (mobile);

-- Optional example. Run once as administrator on a dedicated database.
-- Review existing roles before granting membership. This file grants no login.
CREATE ROLE gw_read_lab NOLOGIN NOSUPERUSER NOBYPASSRLS;
GRANT USAGE ON SCHEMA gateway_cost TO gw_read_lab;
GRANT SELECT ON gateway_cost.requests, gateway_cost.cost_lines, gateway_cost.overhead,
  gateway_cost.attempts, gateway_cost.per_request, gateway_cost.daily, gateway_cost.by_model
  TO gw_read_lab;
-- In a session authorized only for this role, SET ROLE gw_read_lab before the query.

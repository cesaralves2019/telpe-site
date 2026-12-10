-- Warehouse picks items in pairs: how many full pairs per order.
CREATE VIEW units_per_order AS
SELECT
  order_id,
  qty,
  qty / 2 AS full_pairs
FROM stg_orders;

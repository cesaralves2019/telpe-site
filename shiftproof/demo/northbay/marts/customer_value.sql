CREATE VIEW customer_value AS
SELECT
  c.customer_id,
  c.country,
  c.segment,
  COUNT(o.order_id) AS orders,
  COALESCE(SUM(o.amount_cents), 0) AS cents,
  MAX(o.order_date) AS last_order
FROM stg_customers c
LEFT JOIN stg_orders o ON o.customer_id = c.customer_id
GROUP BY c.customer_id, c.country, c.segment;

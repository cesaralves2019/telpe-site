-- Finance's daily numbers. ::numeric keeps the cents exact in PostgreSQL.
CREATE VIEW daily_revenue AS
SELECT
  order_date,
  COUNT(*) AS orders,
  ROUND(SUM(amount_cents)::numeric / 100, 2) AS revenue,
  ROUND((AVG(amount_cents) / 100)::numeric, 2) AS avg_ticket
FROM stg_orders
WHERE status <> 'cancelled'
GROUP BY order_date;

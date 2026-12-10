CREATE VIEW segment_mix AS
SELECT
  c.segment,
  COUNT(*) FILTER (WHERE o.status = 'paid') AS paid,
  COUNT(*) AS total,
  ROUND(100.0 * COUNT(*) FILTER (WHERE o.status = 'paid') / COUNT(*), 1) AS paid_pct
FROM stg_orders o
JOIN stg_customers c ON c.customer_id = o.customer_id
GROUP BY c.segment;

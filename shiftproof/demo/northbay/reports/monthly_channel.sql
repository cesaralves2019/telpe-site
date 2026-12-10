CREATE VIEW monthly_channel AS
SELECT
  TO_CHAR(order_date, 'YYYY-MM') AS month,
  channel,
  COUNT(*) AS orders,
  SUM(amount_cents) AS cents
FROM stg_orders
GROUP BY TO_CHAR(order_date, 'YYYY-MM'), channel;

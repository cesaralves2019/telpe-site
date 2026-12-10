-- Sales by day of the week (0 = Sunday), for the staffing plan.
CREATE VIEW weekday_sales AS
SELECT
  EXTRACT(DOW FROM order_date) AS weekday,
  COUNT(*) AS orders,
  SUM(amount_cents) AS cents
FROM stg_orders
GROUP BY EXTRACT(DOW FROM order_date);

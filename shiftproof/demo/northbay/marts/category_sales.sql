CREATE VIEW category_sales AS
SELECT
  category,
  COUNT(DISTINCT order_id) AS orders,
  SUM(qty) AS units,
  SUM(line_total) AS revenue
FROM stg_order_items
GROUP BY category;

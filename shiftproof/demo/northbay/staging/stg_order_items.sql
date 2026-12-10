CREATE VIEW stg_order_items AS
SELECT
  i.order_id,
  i.product_id,
  p.category,
  i.qty,
  i.unit_price,
  i.unit_price * i.qty AS line_total
FROM order_items i
JOIN products p ON p.id = i.product_id;

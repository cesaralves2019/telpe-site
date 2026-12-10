-- One row per order, cleaned: the source system writes status with stray spaces and mixed case.
CREATE VIEW stg_orders AS
SELECT
  id AS order_id,
  customer_id,
  CAST(created_at AS DATE) AS order_date,
  LOWER(TRIM(status)) AS status,
  amount_cents,
  qty,
  coupon,
  channel
FROM orders;

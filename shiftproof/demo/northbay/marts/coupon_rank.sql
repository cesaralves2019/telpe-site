-- Orders ranked by coupon per customer; orders without a coupon come last in PostgreSQL.
CREATE VIEW coupon_rank AS
SELECT
  customer_id,
  order_id,
  coupon,
  ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY coupon, order_id) AS coupon_rank
FROM stg_orders;

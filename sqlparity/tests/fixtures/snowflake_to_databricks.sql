CREATE OR REPLACE VIEW analytics.latest_orders AS
SELECT customer_id, order_id, IFF(amount > 100, 'big', 'small') AS size,
       DATEADD(day, 7, order_date) AS due_date, amount::NUMBER(10,2) AS amount
FROM raw.orders
QUALIFY ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY order_date DESC) = 1;

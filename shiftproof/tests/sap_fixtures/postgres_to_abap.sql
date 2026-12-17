CREATE TABLE sales.orders (order_id BIGINT PRIMARY KEY, customer_id INT NOT NULL, amount NUMERIC(12,2), created_at DATE, note TEXT);
CREATE VIEW sales.big_customers AS
SELECT o.customer_id, COUNT(*) AS orders, SUM(o.amount) AS total, SUM(o.amount) / COUNT(*) AS avg_amount
FROM sales.orders o
LEFT JOIN sales.customers c ON c.id = o.customer_id
WHERE o.created_at >= CURRENT_DATE - 30 AND c.country IN ('IE', 'PT') AND o.note LIKE 'x%'
GROUP BY o.customer_id
HAVING COUNT(*) > 5;
CREATE VIEW sales.ranked AS
SELECT customer_id, total, ROW_NUMBER() OVER (ORDER BY total DESC) AS rn FROM sales.big_customers;
SELECT customer_id, COALESCE(total, 0) || '-' || UPPER(name) AS label FROM sales.ranked r JOIN sales.customers c ON c.id = r.customer_id ORDER BY total DESC LIMIT 10;

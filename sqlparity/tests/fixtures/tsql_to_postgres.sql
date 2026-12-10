CREATE VIEW dbo.top_customers AS
SELECT TOP 10 c.name, ISNULL(SUM(o.total), 0) AS total, LEN(c.name) AS name_len, GETDATE() AS as_of
FROM dbo.customers c LEFT JOIN dbo.orders o ON o.customer_id = c.id
GROUP BY c.name ORDER BY total DESC;

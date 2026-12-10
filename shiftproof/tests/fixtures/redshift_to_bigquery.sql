CREATE VIEW finance.aging AS
SELECT invoice_id, NVL(paid_at, GETDATE()) AS closed_at,
       DATEDIFF(day, issued_at, NVL(paid_at, GETDATE())) AS days_open,
       LISTAGG(item, ',') WITHIN GROUP (ORDER BY item) AS items
FROM finance.invoices GROUP BY invoice_id, paid_at, issued_at;

CREATE VIEW stg_customers AS
SELECT
  id AS customer_id,
  name,
  SPLIT_PART(email, '@', 2) AS email_domain,
  UPPER(country) AS country,
  signup_date,
  segment
FROM customers;

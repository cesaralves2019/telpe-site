CREATE OR REPLACE VIEW `shop.daily_sales` AS
SELECT DATE_TRUNC(created_at, MONTH) AS month, SAFE_DIVIDE(SUM(revenue), COUNT(DISTINCT user_id)) AS arpu,
       ARRAY_AGG(DISTINCT country IGNORE NULLS) AS countries
FROM `shop.orders`, UNNEST(tags) AS tag
WHERE tag = 'promo'
GROUP BY 1;

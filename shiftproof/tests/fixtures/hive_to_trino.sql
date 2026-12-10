CREATE VIEW logs.sessions AS
SELECT user_id, collect_set(page) AS pages, size(collect_set(page)) AS n_pages,
       from_unixtime(min(ts), 'yyyy-MM-dd') AS first_day, nvl(country, 'unknown') AS country
FROM logs.events LATERAL VIEW explode(tags) t AS tag
GROUP BY user_id, country;

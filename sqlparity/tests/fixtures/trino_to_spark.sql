CREATE OR REPLACE VIEW web.visits AS
SELECT url_extract_host(url) AS host, approx_distinct(user_id) AS users,
       date_format(ts, '%Y-%m-%d') AS day, element_at(tags, 1) AS first_tag,
       CAST(json_extract(payload, '$.ref') AS varchar) AS ref
FROM web.hits GROUP BY 1, 3, 4, 5;

CREATE VIEW `app`.`signups` AS
SELECT DATE_FORMAT(created_at, '%Y-%m') AS month, IFNULL(source, 'direct') AS source, COUNT(*) AS n,
       GROUP_CONCAT(DISTINCT plan ORDER BY plan SEPARATOR ',') AS plans
FROM `app`.`users` GROUP BY 1, 2;

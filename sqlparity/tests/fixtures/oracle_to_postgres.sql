CREATE OR REPLACE VIEW hr.staff AS
SELECT employee_id, NVL(commission_pct, 0) AS commission, TO_CHAR(hire_date, 'YYYY-MM') AS hired,
       DECODE(status, 'A', 'active', 'inactive') AS status_label, SYSDATE AS as_of
FROM hr.employees;

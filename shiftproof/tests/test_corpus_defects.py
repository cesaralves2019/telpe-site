"""What the corpus (SQL that is not ours) found: each of these was silent, or refused by the new engine, before."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import shiftproof as S  # noqa: E402


def one(sql, src, dst):
    it = json.loads(S.convert(sql, json.dumps({"source": src, "target": dst, "output": "sql"})))["items"][0]
    it["sql"] = " ".join(it["target_sql"].split()).replace("( ", "(").replace(" )", ")")
    it["levels"] = {f["code"]: f["level"] for f in it["findings"]}
    return it


# AVG of DECIMAL(15,2): 94.93 in Trino, 94.925 in Spark, all the digits in PostgreSQL and DuckDB
@pytest.mark.parametrize("src,dst,warns", [("trino", "spark", True), ("athena", "databricks", True), ("spark", "duckdb", True), ("postgres", "trino", True),
                                           ("duckdb", "postgres", False), ("mysql", "spark", True), ("athena", "trino", False)])
def test_an_average_keeps_other_decimals(src, dst, warns):
    assert ("avg_scale" in one("SELECT AVG(price) AS a FROM t", src, dst)["levels"]) == warns


def test_an_average_of_doubles_is_the_same_everywhere():
    assert "avg_scale" not in one("SELECT AVG(CAST(price AS DOUBLE)) AS a FROM t", "trino", "spark")["levels"]


# SUM(a) / SUM(b) of decimals: 6 decimals in Spark and Trino's own rule, all of them in PostgreSQL and DuckDB
@pytest.mark.parametrize("src,dst", [("postgres", "trino"), ("spark", "duckdb"), ("duckdb", "spark"), ("spark", "trino")])
def test_a_division_of_decimals_keeps_other_decimals(src, dst):
    assert one("SELECT 100.00 * SUM(a) / SUM(b) AS p FROM t", src, dst)["levels"]["div_scale"] == "warning"


def test_a_division_of_doubles_is_the_same_everywhere():
    assert "div_scale" not in one("SELECT CAST(a AS DOUBLE) / b AS p FROM t", "spark", "duckdb")["levels"]


# x / 0: infinity in DuckDB, NULL in MySQL and SQLite, an error in the others
def test_division_by_zero_in_duckdb():
    assert one("SELECT a / b AS p FROM t", "duckdb", "postgres")["levels"]["div_zero"] == "warning"
    assert "div_zero" not in one("SELECT a / 100 AS p FROM t", "duckdb", "postgres")["levels"]


def test_division_by_zero_in_mysql_stays_null_in_spark():
    it = one("SELECT a / b AS p, a / 2 AS h FROM t", "mysql", "spark")
    assert "a / NULLIF(b, 0) AS p, a / 2 AS h" in it["sql"] and it["levels"]["div_null"] == "fixed"


# ORDER BY CASE WHEN alias = 0: PostgreSQL and SQL Server only know the alias when it stands alone
@pytest.mark.parametrize("dst", ["postgres", "redshift", "tsql"])
def test_an_alias_inside_an_order_by_expression(dst):
    it = one("SELECT x, a + b AS lvl FROM t ORDER BY lvl DESC, CASE WHEN lvl = 0 THEN x END", "trino", dst)
    assert "CASE WHEN a + b = 0 THEN x END" in it["sql"].replace("(a + b)", "a + b") and "ORDER BY lvl" in it["sql"].replace("[lvl]", "lvl")
    assert it["levels"]["order_alias"] == "fixed"


def test_an_alias_that_is_also_a_column_is_left_alone():
    it = one("SELECT a + 1 AS a FROM t ORDER BY CASE WHEN a = 0 THEN 1 END", "trino", "postgres")
    assert "CASE WHEN a = 0" in it["sql"] and it["levels"]["order_alias_unsure"] == "warning"


# ROUND(double, 2) does not exist in PostgreSQL
def test_round_of_a_double_in_postgres():
    assert "ROUND(CAST(CAST(a AS DOUBLE PRECISION) / b AS DECIMAL), 2)" in one("SELECT ROUND(CAST(a AS DOUBLE) / b, 2) AS r FROM t", "trino", "postgres")["sql"]
    assert "AS DECIMAL), 2)" in one("SELECT ROUND(a / b, 2) AS r FROM t", "spark", "postgres")["sql"]
    assert "ROUND(a, 2)" in one("SELECT ROUND(a, 2) AS r FROM t", "spark", "postgres")["sql"]


# a date and a text: Trino, Presto and Athena refuse to compare them, the others convert the text
def test_a_date_next_to_a_text_in_trino():
    it = one("SELECT 1 AS x FROM t WHERE d BETWEEN '2002-2-01' AND (CAST('2002-2-01' AS DATE) + INTERVAL '60' DAY)", "spark", "trino")
    assert "BETWEEN CAST('2002-02-01' AS DATE) AND" in it["sql"] and it["levels"]["date_text"] == "fixed"


@pytest.mark.parametrize("where", ["d = '2000-01-03'", "d IN ('2000-01-03', '2000-02-01')", "d BETWEEN '2000-01-03' AND '2000-02-01'"])
def test_a_column_next_to_a_text_that_looks_like_a_date_in_trino(where):
    assert one(f"SELECT 1 AS x FROM t WHERE {where}", "postgres", "athena")["levels"]["date_text_unsure"] == "warning"
    assert "date_text_unsure" not in one(f"SELECT 1 AS x FROM t WHERE {where}", "athena", "trino")["levels"]
    assert "date_text_unsure" not in one(f"SELECT 1 AS x FROM t WHERE {where}", "trino", "postgres")["levels"]


# GROUP BY ROLLUP (a, b): a and b are grouped. They were taken for loose columns: MySQL's became MAX(a), wrong
# rows, and the others were refused for nothing
@pytest.mark.parametrize("group", ["ROLLUP (a, b)", "a, CUBE (b)", "GROUPING SETS ((a, b), (a), ())"])
def test_columns_inside_rollup_are_grouped(group):
    it = one(f"SELECT a, b, SUM(n) AS s FROM t GROUP BY {group}", "postgres", "duckdb")
    assert "group_by_missing" not in it["levels"]
    it = one(f"SELECT a, x, SUM(n) AS s FROM t GROUP BY {group}", "postgres", "duckdb")
    assert it["levels"]["group_by_missing"] == "error"


def test_mysql_rollup_keeps_its_columns():
    it = one("SELECT a, b, SUM(n) AS s FROM t GROUP BY ROLLUP (a, b)", "mysql", "postgres")
    assert "MAX(" not in it["sql"] and "group_by_any" not in it["levels"]


# MySQL has no FULL JOIN: it becomes two joins and a UNION ALL, and an aggregate would come out once per half
@pytest.mark.parametrize("sql", ["SELECT COUNT(*) AS n FROM a FULL OUTER JOIN b ON a.id = b.id", "SELECT DISTINCT a.x FROM a FULL JOIN b ON a.id = b.id",
                                 "SELECT a.x, SUM(b.n) AS n FROM a FULL JOIN b ON a.id = b.id GROUP BY a.x",
                                 "SELECT a.x FROM a FULL JOIN b ON a.id = b.id FULL JOIN d ON d.id = b.id"])
def test_a_full_join_that_mysql_cannot_split(sql):
    assert one(sql, "postgres", "mysql")["levels"]["full_join"] == "error"


def test_a_plain_full_join_still_goes_to_mysql():
    assert "full_join" not in one("SELECT a.x, b.y FROM a FULL JOIN b ON a.id = b.id", "postgres", "mysql")["levels"]


# ORDER BY of a grouped expression: the NULLS order was written with the expression again, which MySQL refuses
def test_the_nulls_order_of_a_grouped_expression_in_mysql():
    it = one("SELECT SUBSTR(name, 1, 2) AS s, COUNT(*) AS n FROM t GROUP BY SUBSTR(name, 1, 2) ORDER BY SUBSTR(name, 1, 2), n", "postgres", "mysql")
    assert "ORDER BY CASE WHEN ANY_VALUE(SUBSTRING(name, 1, 2)) IS NULL THEN 1 ELSE 0 END, SUBSTRING(name, 1, 2)" in it["sql"], it["sql"]

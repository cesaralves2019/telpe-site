"""The 17 defects of the external review (Dec 2026), and what turned up next to them. Each number is the review's."""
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


# ---- 1. T-SQL + between texts
@pytest.mark.parametrize("dst", ["postgres", "snowflake"])
def test_01_the_whole_chain_of_plus_becomes_concatenation(dst):
    it = one("SELECT first_name + ' ' + last_name AS n FROM p", "tsql", dst)
    assert "first_name || ' ' || last_name AS n" in it["sql"]
    assert it["status"] == ("fixed" if dst == "postgres" else "unverified") and it["levels"]["tsql_plus_concat"] == "fixed"


def test_01_text_is_known_by_functions_and_casts_and_sums_stay_sums():
    assert "UPPER(a) || b" in one("SELECT UPPER(a) + b AS x FROM p", "tsql", "postgres")["sql"]
    assert "CAST(id AS VARCHAR(10)) || code" in one("SELECT CAST(id AS VARCHAR(10)) + code AS x FROM p", "tsql", "postgres")["sql"]
    assert "a + b + 1" in one("SELECT a + b + 1 AS x FROM p", "tsql", "postgres")["sql"]


def test_01_national_text_joins_too():
    assert "name || ' (' || code || ')' AS l" in one("SELECT name + N' (' + code + N')' AS l FROM t", "tsql", "postgres")["sql"]


def test_01_digits_in_quotes_are_a_doubt_not_a_fact():
    # qty + '1' is a sum when qty is a number, and a concatenation when it is text
    assert one("SELECT qty + '1' AS x FROM p", "tsql", "postgres")["levels"]["tsql_plus_unsure"] == "warning"


def test_01_mysql_gets_concat_because_its_double_bar_means_or():
    assert "CONCAT(a, ' ', b)" in one("SELECT a + ' ' + b AS x FROM p", "tsql", "mysql")["sql"]


# ---- 2. CONNECT BY
TREE = "SELECT employee_id, manager_id, LEVEL AS lvl FROM employees START WITH manager_id IS NULL CONNECT BY PRIOR employee_id = manager_id"


def test_02_a_simple_hierarchy_becomes_a_recursive_cte():
    it = one(TREE + " ORDER BY employee_id", "oracle", "postgres")
    assert it["sql"].startswith("WITH RECURSIVE employees_tree AS (")
    assert "CONNECT" not in it["sql"] and "PRIOR" not in it["sql"]
    assert it["levels"]["connect_by"] == "fixed" and it["status"] == "fixed"


def test_02_without_order_by_the_row_order_is_reported():
    assert one(TREE, "oracle", "postgres")["levels"]["connect_by_order"] == "warning"


def test_02_the_recursive_cte_returns_oracles_rows():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("CREATE TABLE employees AS SELECT * FROM (VALUES (1, NULL, 'a'), (2, 1, 'b'), (3, 1, 'c'), (4, 2, 'd'), (5, 4, 'e'), (9, 8, 'z')) t(employee_id, manager_id, name)")
    q = one("SELECT e.name, LEVEL FROM employees e WHERE e.name <> 'b' START WITH e.manager_id IS NULL "
            "CONNECT BY PRIOR e.employee_id = e.manager_id AND LEVEL <= 3 ORDER BY 1", "oracle", "duckdb")["target_sql"]
    # WHERE filters after the tree is built: d stays although its boss b is filtered out
    assert con.execute(q).fetchall() == [("a", 1), ("c", 2), ("d", 3)]
    q = one("WITH x AS (SELECT * FROM employees) SELECT employee_id, LEVEL AS lvl FROM x START WITH manager_id = 1 "
            "CONNECT BY PRIOR employee_id = manager_id ORDER BY lvl, employee_id", "oracle", "duckdb")["target_sql"]
    assert con.execute(q).fetchall() == [(2, 1), (3, 1), (4, 2), (5, 3)]
    q = one("SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= 4", "oracle", "duckdb")["target_sql"]
    assert sorted(con.execute(q).fetchall()) == [(1,), (2,), (3,), (4,)]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM emp START WITH boss IS NULL CONNECT BY PRIOR id = boss",
    "SELECT id, SYS_CONNECT_BY_PATH(name, '/') AS p FROM emp START WITH boss IS NULL CONNECT BY PRIOR id = boss",
    "SELECT id FROM emp START WITH boss IS NULL CONNECT BY NOCYCLE PRIOR id = boss",
    "SELECT id FROM emp START WITH boss IS NULL CONNECT BY PRIOR id = boss ORDER SIBLINGS BY name",
    "SELECT e.id FROM emp e JOIN dept d ON d.id = e.dept START WITH e.boss IS NULL CONNECT BY PRIOR e.id = e.boss",
])
def test_02_any_other_hierarchy_is_an_error(sql):
    assert one(sql, "oracle", "postgres")["status"] == "error"


def test_02_snowflake_has_connect_by_but_not_nocycle():
    assert one("SELECT id FROM emp START WITH boss IS NULL CONNECT BY PRIOR id = boss", "oracle", "snowflake")["status"] != "error"
    assert one("SELECT id FROM emp START WITH boss IS NULL CONNECT BY NOCYCLE PRIOR id = boss", "oracle", "snowflake")["status"] == "error"


# ---- 3. ROWNUM
def test_03_rownum_left_in_the_output_is_an_error():
    it = one("SELECT ROWNUM AS r, a FROM t", "oracle", "postgres")
    assert it["levels"]["rownum"] == "error" and it["status"] == "error"
    assert one("SELECT COUNT(*) AS n FROM t WHERE ROWNUM <= 10", "oracle", "postgres")["status"] == "error"


def test_03_top_n_keeps_the_limit_next_to_its_order_by():
    it = one("SELECT * FROM (SELECT a FROM t ORDER BY a) WHERE ROWNUM <= 10", "oracle", "trino")
    assert "ORDER BY a LIMIT 10) " in it["sql"] + " " and it["levels"]["rownum_limit"] == "fixed"


def test_03_a_filter_next_to_rownum_still_becomes_a_limit():
    assert one("SELECT a FROM t WHERE a > 1 AND ROWNUM < 5", "oracle", "postgres")["sql"] == "SELECT a FROM t WHERE a > 1 LIMIT 4"


# ---- 4. dates minus dates in Oracle
def test_04_sysdate_minus_a_date_is_still_a_number_of_days():
    it = one("SELECT SYSDATE - hire_date AS d FROM emp", "oracle", "postgres")
    assert "EXTRACT(EPOCH FROM" in it["sql"].upper() and "86400" in it["sql"]
    assert it["levels"]["oracle_date_minus"] == "fixed"


def test_04_a_column_that_may_not_be_a_date_is_a_warning():
    assert one("SELECT SYSDATE - hiredt2 AS d FROM emp", "oracle", "postgres")["levels"]["oracle_date_minus_unsure"] == "warning"
    assert one("SELECT end_date - start_date AS d FROM emp", "oracle", "postgres")["levels"]["oracle_date_minus_unsure"] == "warning"


def test_04_sysdate_minus_a_number_moves_by_days():
    assert "CURRENT_TIMESTAMP - INTERVAL '7 DAY'" in one("SELECT SYSDATE - 7 AS d FROM emp", "oracle", "postgres")["sql"]
    assert one("SELECT SYSDATE - 1/24 AS d FROM emp", "oracle", "postgres")["levels"]["oracle_date_plus"] == "fixed"


# ---- 5. date patterns
@pytest.mark.parametrize("src", ["snowflake", "oracle"])
@pytest.mark.parametrize("fn", ["TO_CHAR", "TO_VARCHAR"])
def test_05_the_date_pattern_is_translated(src, fn):
    if (src, fn) == ("oracle", "TO_VARCHAR"):
        pytest.skip("not an Oracle function")
    it = one(f"SELECT {fn}(ts, 'YYYY-MM-DD HH24:MI:SS') AS s FROM t", src, "databricks")
    assert "DATE_FORMAT(ts, 'yyyy-MM-dd HH:mm:ss')" in it["sql"]
    f = next(f for f in it["findings"] if f["code"] == "datetime_pattern")
    assert "YYYY-MM-DD HH24:MI:SS" in f["en"] and "yyyy-MM-dd HH:mm:ss" in f["en"]


def test_05_a_pattern_or_number_format_that_would_be_lost_is_an_error():
    # Spark has no quarter-of-century: anything left untranslated in the pattern stops the statement
    assert one("SELECT TO_CHAR(ts, 'YYYY J') AS s FROM t", "oracle", "spark")["status"] == "error"
    assert one("SELECT TO_CHAR(n, '999,990.00') AS s FROM t", "oracle", "trino")["status"] == "error"


# ---- 6. FLATTEN
def test_06_flatten_becomes_variant_explode():
    it = one("SELECT t.id, f.value:sku::string AS sku, f.index AS i FROM t, LATERAL FLATTEN(input => t.items) f", "snowflake", "databricks")
    assert "LATERAL VARIANT_EXPLODE(t.items) AS f" in it["sql"] and "f.pos AS i" in it["sql"]
    assert it["levels"]["flatten"] == "warning" and it["status"] == "warning"
    assert "VARIANT_EXPLODE_OUTER(t.items)" in one("SELECT f.value FROM t, LATERAL FLATTEN(input => t.items, outer => true) f", "snowflake", "databricks")["sql"]
    assert "VARIANT_EXPLODE(t.items)" in one("SELECT f.value FROM t, TABLE(FLATTEN(t.items)) f", "snowflake", "databricks")["sql"]


@pytest.mark.parametrize("sql", [
    "SELECT f.path FROM t, LATERAL FLATTEN(input => t.items) f",
    "SELECT f.value FROM t, LATERAL FLATTEN(input => t.items, recursive => true) f",
    "SELECT f.* FROM t, LATERAL FLATTEN(input => t.items) f",
])
def test_06_what_variant_explode_does_not_give_is_an_error(sql):
    assert one(sql, "snowflake", "databricks")["status"] == "error"


# ---- 7. ~*
def test_07_regex_that_ignores_case():
    assert "REGEXP_LIKE(name, '(?i)^ab')" in one("SELECT id FROM t WHERE name ~* '^ab'", "postgres", "databricks")["sql"]
    assert "NOT REGEXP_LIKE(name, '(?i)^ab')" in one("SELECT id FROM t WHERE name !~* '^ab'", "postgres", "databricks")["sql"]
    assert "REGEXP_LIKE(name, '(?i)^ab')" in one("SELECT id FROM t WHERE name ~* '^ab'", "postgres", "trino")["sql"]


def test_07_snowflake_anchors_the_pattern_so_a_search_needs_regexp_instr():
    assert "REGEXP_INSTR(name, 'ab', 1, 1, 0, 'i') > 0" in one("SELECT id FROM t WHERE name ~* 'ab'", "postgres", "snowflake")["sql"]


# ---- 8. @> on arrays
def test_08_array_contains_all():
    it = one("SELECT id FROM t WHERE tags @> ARRAY['vip']", "postgres", "databricks")
    assert "ARRAY_SIZE(ARRAY_EXCEPT(ARRAY('vip'), tags)) = 0" in it["sql"] and it["status"] == "fixed"
    assert "CARDINALITY(ARRAY_EXCEPT(tags, ARRAY['a', 'b'])) = 0" in one("SELECT id FROM t WHERE tags <@ ARRAY['a','b']", "postgres", "trino")["sql"]
    assert one("SELECT id FROM t WHERE tags && ARRAY['vip']", "postgres", "databricks")["status"] != "error"
    assert one("SELECT id FROM t WHERE doc @> '{\"a\": 1}'", "postgres", "databricks")["status"] == "error"


# ---- 9. DISTINCT ON and QUALIFY keep the outer ORDER BY and LIMIT
def test_09_distinct_on_keeps_the_final_order():
    it = one("SELECT DISTINCT ON (customer_id) customer_id, amount FROM orders ORDER BY customer_id, amount DESC", "postgres", "databricks")
    assert it["sql"].rstrip().endswith("ORDER BY customer_id NULLS LAST, amount DESC NULLS FIRST") and it["status"] == "fixed"


@pytest.mark.parametrize("dst", ["sqlite", "duckdb"])
@pytest.mark.parametrize("sql,src,rows", [
    ("SELECT DISTINCT ON (1) c, a FROM o ORDER BY 1, 2 DESC LIMIT 2", "postgres", [(1, 9), (2, 7)]),
    ("SELECT DISTINCT ON (c) a AS x FROM o ORDER BY c DESC, d", "postgres", [(8,), (7,), (5,)]),
    ("SELECT c, a FROM o QUALIFY ROW_NUMBER() OVER (PARTITION BY c ORDER BY a DESC) = 1 ORDER BY d DESC LIMIT 2", "snowflake", [(3, 8), (2, 7)]),
])
def test_09_rows_and_order_on_real_engines(sql, src, rows, dst):
    q = one(sql, src, dst)["target_sql"]
    con = __import__("sqlite3").connect(":memory:") if dst == "sqlite" else pytest.importorskip("duckdb").connect()
    con.execute("CREATE TABLE o (c INT, a INT, d INT)")
    con.execute("INSERT INTO o VALUES (1, 5, 1), (1, 9, 2), (2, 7, 3), (2, 1, 9), (3, 8, 5)")
    assert con.execute(q).fetchall() == rows


def test_09_select_star_would_gain_a_helper_column():
    assert one("SELECT * FROM t QUALIFY ROW_NUMBER() OVER (PARTITION BY a ORDER BY b) = 1", "snowflake", "postgres")["status"] == "error"
    assert "QUALIFY" in one("SELECT DISTINCT ON (a) * FROM t ORDER BY a, b", "postgres", "databricks")["sql"]


# ---- 10. SAFE_CAST
def test_10_safe_cast_still_returns_null():
    it = one("SELECT SAFE_CAST(x AS INT64) AS x FROM t", "bigquery", "snowflake")
    assert "TRY_CAST(CAST(x AS VARCHAR) AS BIGINT)" in it["sql"] and it["levels"]["safe_cast"] == "warning"
    assert one("SELECT CAST(x AS INT64) AS x FROM t", "bigquery", "snowflake")["sql"] == "SELECT CAST(x AS BIGINT) AS x FROM t"


# ---- 11. wildcard tables
def test_11_wildcard_tables_are_an_error():
    it = one("SELECT id FROM `p.d.events_*` WHERE _TABLE_SUFFIX BETWEEN '20260101' AND '20260131'", "bigquery", "snowflake")
    assert it["status"] == "error" and it["levels"]["missing_construct"] == "error"


# ---- 12. MySQL text in sums, and NOW()
def test_12_a_number_in_quotes_and_now():
    it = one("SELECT '1' + 1 AS a, NOW() AS n", "mysql", "bigquery")
    assert it["sql"] == "SELECT 1 + 1 AS a, CURRENT_DATETIME() AS n"
    assert it["levels"]["mysql_text_number"] == "fixed" and it["levels"]["now"] == "warning"
    assert not any("does not know" in f["en"] or "NOW() does not exist" in f["en"] for f in it["findings"])


# ---- 13. columns outside GROUP BY
def test_13_a_loose_group_by_picks_any_value_and_says_so():
    it = one("SELECT id, name, COUNT(*) AS c FROM t GROUP BY id", "mysql", "postgres")
    assert it["levels"]["group_by_any"] == "warning" and it["status"] == "warning"
    assert "id, MAX(name) AS name, COUNT(*) AS c" in it["sql"] or "ANY_VALUE(name) AS name" in it["sql"]
    assert one("SELECT id, name, MAX(d) AS c FROM t GROUP BY id", "sqlite", "postgres")["status"] == "error"


# ---- 14. CONVERT with a style
def test_14_the_message_quotes_the_users_convert():
    it = one("SELECT CONVERT(varchar(8), d, 112) AS s FROM t", "tsql", "postgres")
    assert "CAST(TO_CHAR(d, 'YYYYMMDD') AS VARCHAR(8))" in it["sql"]
    text = " ".join(f["en"] + f["pt"] for f in it["findings"])
    assert "TRY_CAST" not in text and "112" in text and "CONVERT(" in text


def test_14_an_unknown_style_is_an_error_and_plain_convert_a_cast():
    assert one("SELECT CONVERT(varchar(30), d, 999) AS s FROM t", "tsql", "postgres")["status"] == "error"
    it = one("SELECT CONVERT(int, x) AS s FROM t", "tsql", "databricks")
    assert "CAST(x AS INT)" in it["sql"] and "TRY_CAST" not in it["sql"]
    assert "DATE_FORMAT(d, 'yyMMdd')" in one("SELECT CONVERT(varchar(6), d, 12) AS s FROM t", "tsql", "databricks")["sql"]


# ---- 15. DATEDIFF(day)
def test_15_days_between_two_dates():
    it = one("SELECT DATEDIFF(day, a, b) AS n FROM t", "tsql", "postgres")
    assert it["sql"] == "SELECT CAST(b AS DATE) - CAST(a AS DATE) AS n FROM t"
    assert "DATEDIFF(DAY, a, b)" in next(f["en"] for f in it["findings"] if f["code"] == "tsql_datediff_day")
    assert "(CAST(b AS DATE) - CAST(a AS DATE)) * 2" in one("SELECT DATEDIFF(day, a, b) * 2 AS n FROM t", "tsql", "postgres")["sql"]


# ---- 16. Teradata FORMAT, DATE and SAMPLE
def test_16_format_date_and_sample():
    it = one("SELECT d (FORMAT 'YYYY-MM-DD') AS s, DATE AS today FROM t "
             "QUALIFY ROW_NUMBER() OVER (PARTITION BY a ORDER BY b) = 1 SAMPLE 100", "teradata", "snowflake")
    assert "TO_CHAR(CAST(d AS TIMESTAMP), 'yyyy-mm-DD') AS s" in it["sql"] or "TO_CHAR(d, 'yyyy-mm-DD') AS s" in it["sql"]
    assert "CURRENT_DATE AS today" in it["sql"]
    assert it["sql"].startswith("SELECT * FROM (SELECT") and it["sql"].endswith("AS _s TABLESAMPLE (100 ROWS)")
    assert it["levels"]["td_format"] == "warning" and it["status"] == "warning"


def test_16_sample_belongs_to_the_whole_query():
    assert one("SELECT DISTINCT a FROM t, u SAMPLE 10", "teradata", "snowflake")["sql"] == \
        "SELECT * FROM (SELECT DISTINCT a FROM t, u) AS _s TABLESAMPLE (10 ROWS)"
    assert one("SELECT a FROM t SAMPLE .25", "teradata", "snowflake")["sql"].endswith("TABLESAMPLE (25)")


def test_16_format_inside_a_cast_and_number_formats():
    assert "'yyyymm') AS CHAR(6))" in one("SELECT CAST(CAST(d AS FORMAT 'YYYYMM') AS CHAR(6)) AS s FROM t", "teradata", "snowflake")["sql"]
    assert one("SELECT n (FORMAT 'ZZ9.99') AS s FROM t", "teradata", "snowflake")["status"] == "error"


# ---- 17. ARRAY_AGG with ORDER BY and LIMIT
def test_17_array_agg_for_snowflake():
    it = one("SELECT k, ARRAY_AGG(x IGNORE NULLS ORDER BY ts LIMIT 3) AS xs FROM t GROUP BY k", "bigquery", "snowflake")
    assert "ARRAY_SLICE(ARRAY_AGG(x) WITHIN GROUP (ORDER BY ts NULLS FIRST), 0, 3) AS xs" in it["sql"]
    assert it["levels"]["array_agg_limit"] == "fixed" and it["status"] == "fixed"


def test_17_arrays_that_kept_nulls_lose_them_in_snowflake():
    it = one("SELECT ARRAY_AGG(x ORDER BY ts) AS xs FROM t", "postgres", "snowflake")
    assert "ARRAY_AGG(x) WITHIN GROUP (ORDER BY ts)" in it["sql"] and it["levels"]["array_agg_nulls"] == "warning"


# ---- found while checking the fixes on the real engines
def test_json_kept_as_text_is_cast_for_postgres():
    assert "JSON_EXTRACT_PATH_TEXT(CAST(j AS JSON), 'a')" in one("SELECT JSON_EXTRACT_SCALAR(j, '$.a') AS x FROM t", "trino", "postgres")["sql"]


def test_no_finding_mentions_a_cast_the_user_did_not_write():
    for dst in ("postgres", "databricks", "snowflake", "bigquery"):
        it = one("SELECT CONVERT(varchar(10), d, 120) AS s, DATEDIFF(day, a, b) AS n FROM t", "tsql", dst)
        assert not [f["en"] for f in it["findings"] if "TRY_CAST" in f["en"] or "DATETIME2" in f["en"]], dst

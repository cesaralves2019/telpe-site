"""PySpark (DataFrame API) as a target.

The structure tests always run. The equivalence tests run each query twice on a real local Spark, as the
Spark SQL Shiftproof writes and as the DataFrame code it writes, and need the same rows from both. They run
where pyspark and Java are installed (the live-engines workflow), and are skipped elsewhere.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import dataframe  # noqa: E402
import shiftproof  # noqa: E402


def conv(sql, source="spark", output="dataframe", **kw):
    return json.loads(shiftproof.convert(sql, json.dumps(dict({"source": source, "target": "pyspark", "output": output}, **kw))))


def script(r):
    return r["files"][0]["content"]


# ------------------------------------------------------------------ structure

def test_target_is_offered():
    assert shiftproof.outputs_for("pyspark")[0] == "dataframe"
    r = conv("CREATE VIEW v AS SELECT a, SUM(b) AS s FROM t GROUP BY a", source="postgres")
    assert r["target"] == "pyspark" and r["output"] == "dataframe"
    code = script(r)
    assert "from pyspark.sql import functions as F" in code
    assert ".groupBy(" in code and "F.sum(F.col('b'))" in code
    assert "spark.sql(" not in code.split("# v", 1)[1]
    compile(code, "job.py", "exec")


def test_glue_variant_and_aliases():
    r = conv("SELECT a FROM t WHERE b > 1", source="tsql", output="dataframe_glue")
    code = script(r)
    assert "from awsglue.context import GlueContext" in code and "job.commit()" in code and ".where(" in code
    compile(code, "job.py", "exec")
    assert shiftproof._engine_name("PySpark", "target") == "pyspark"


def test_unsupported_shape_is_kept_as_sql_and_reported():
    r = conv("CREATE VIEW v AS SELECT * FROM o WHERE EXISTS (SELECT 1 FROM c WHERE c.id = o.cid)")
    code = script(r)
    assert "# Kept as Spark SQL: a subquery in WHERE." in code and "spark.sql(" in code
    codes = [f["code"] for f in r["items"][0]["findings"]]
    assert "df_sql_kept" in codes


def test_spark_sql_outputs_still_there():
    r = conv("SELECT a FROM t", output="sql")
    assert r["files"][0]["path"] == "shiftproof_spark.sql"
    r = conv("SELECT a FROM t", output="pyspark")
    assert 'spark.sql(sql)' in script(r)


def test_dependencies_use_python_variables():
    r = conv("CREATE VIEW a AS SELECT x FROM t;\nCREATE VIEW b AS SELECT x FROM a WHERE x > 0;")
    code = script(r)
    assert "b = (\n    a.alias('a')" in code


def test_report_names_pyspark():
    r = conv("SELECT a FROM t", source="postgres")
    assert "→ PySpark" in shiftproof.report_markdown(r)


def test_from_abap():
    r = conv("SELECT carrid, connid FROM spfli WHERE carrid = 'LH' INTO TABLE @DATA(lt).", source="abap")
    assert r["target"] == "pyspark"
    compile(script(r), "job.py", "exec")


# ------------------------------------------------------------------ equivalence on real Spark

try:
    import pyspark
except ImportError:
    pyspark = None

ORDERS = [
    (1, 10, "2026-01-01", 120.50, "paid", None), (2, 10, "2026-01-01", 80.00, "shipped", "gift"),
    (3, 11, "2026-01-02", 15.25, "cancelled", None), (4, 12, "2026-01-02", 300.00, "paid", "Rush"),
    (5, None, "2026-01-03", 42.00, "paid", None), (6, 11, "2026-01-03", None, "paid", "rush"),
    (7, 13, "2026-01-03", 999.99, "shipped", None), (8, 10, "2026-01-04", 0.00, "paid", ""),
]
CUSTOMERS = [(10, "Ana", "EU"), (11, "Bo", "US"), (12, "Cy", None), (14, "Di", "EU")]

QUERIES = [
    ("spark", "SELECT id, amount FROM shop.orders WHERE status = 'paid' AND amount > 50"),
    ("spark", "SELECT o.id, c.name, c.region FROM shop.orders o JOIN shop.customers c ON o.customer_id = c.id"),
    ("spark", "SELECT o.id, c.name FROM shop.orders o LEFT JOIN shop.customers c ON o.customer_id = c.id"),
    ("spark", "SELECT o.id, c.name FROM shop.orders o RIGHT JOIN shop.customers c ON o.customer_id = c.id"),
    ("spark", "SELECT o.id, c.name FROM shop.orders o FULL OUTER JOIN shop.customers c ON o.customer_id = c.id"),
    ("spark", "SELECT c.region, COUNT(*) AS n, SUM(o.amount) AS total, AVG(o.amount) AS avg_amt, MIN(o.order_date) AS first "
              "FROM shop.orders o JOIN shop.customers c ON o.customer_id = c.id GROUP BY c.region HAVING COUNT(*) > 1 ORDER BY total DESC"),
    ("spark", "SELECT status, COUNT(DISTINCT customer_id) AS buyers, ROUND(SUM(amount) / COUNT(*), 2) AS per_order FROM shop.orders GROUP BY status"),
    ("spark", "SELECT COUNT(*) AS n, SUM(amount) AS s FROM shop.orders"),
    ("spark", "SELECT order_date, COUNT(*) FROM shop.orders GROUP BY 1 ORDER BY 1"),
    ("spark", "SELECT id, CASE WHEN amount >= 100 THEN 'big' WHEN amount > 0 THEN 'small' ELSE 'none' END AS size, "
              "COALESCE(note, 'n/a') AS note2, UPPER(status) AS st, LENGTH(note) AS ln FROM shop.orders"),
    ("spark", "SELECT DISTINCT status FROM shop.orders ORDER BY status"),
    ("spark", "SELECT id, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY amount DESC NULLS LAST, id) AS rn, "
              "SUM(amount) OVER (PARTITION BY customer_id) AS cust_total FROM shop.orders"),
    ("spark", "WITH big AS (SELECT customer_id, amount FROM shop.orders WHERE amount > 50) "
              "SELECT customer_id, MAX(amount) AS top FROM big GROUP BY customer_id"),
    ("spark", "SELECT id FROM shop.orders WHERE customer_id IN (SELECT id FROM shop.customers WHERE region = 'EU')"),
    ("spark", "SELECT id, status FROM shop.orders WHERE status = 'paid' UNION SELECT id, name FROM shop.customers"),
    ("spark", "SELECT customer_id FROM shop.orders UNION ALL SELECT id FROM shop.customers"),
    ("spark", "SELECT customer_id FROM shop.orders INTERSECT SELECT id FROM shop.customers"),
    ("spark", "SELECT id FROM shop.customers EXCEPT SELECT customer_id FROM shop.orders"),
    ("spark", "SELECT id, amount FROM shop.orders ORDER BY amount DESC NULLS LAST, id LIMIT 3"),
    ("spark", "SELECT x.region, x.n FROM (SELECT region, COUNT(*) AS n FROM shop.customers GROUP BY region) x WHERE x.n > 1"),
    ("spark", "SELECT id, CAST(amount AS INT) AS a_int, amount * 2 + 1 AS calc, amount / 3 AS third, id % 3 AS m FROM shop.orders"),
    ("spark", "SELECT id FROM shop.orders WHERE note LIKE 'r%' OR note IS NULL OR amount BETWEEN 10 AND 50"),
    ("spark", "SELECT id, NOT (amount > 100) AS small FROM shop.orders WHERE status <> 'cancelled'"),
    ("spark", "SELECT o.id FROM shop.orders o LEFT SEMI JOIN shop.customers c ON o.customer_id = c.id"),
    ("spark", "SELECT o.id FROM shop.orders o LEFT ANTI JOIN shop.customers c ON o.customer_id = c.id"),
    ("spark", "SELECT o.id, c.id AS cid FROM shop.orders o CROSS JOIN shop.customers c WHERE o.id < 3"),
    ("spark", "SELECT region, name FROM shop.customers c JOIN (SELECT customer_id FROM shop.orders) o ON o.customer_id = c.id GROUP BY region, name"),
    ("spark", "SELECT id, amount, AVG(amount) OVER (ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) AS mov FROM shop.orders"),
    ("spark", "SELECT customer_id, SUM(amount) FROM shop.orders GROUP BY customer_id ORDER BY SUM(amount) DESC NULLS LAST, customer_id"),
    ("spark", "SELECT id, YEAR(order_date) AS y, MONTH(order_date) AS m, order_date + INTERVAL 1 DAY AS nxt FROM shop.orders"),
    ("spark", "SELECT id, amount * 2, UPPER(status), COALESCE(note, 'x'), amount > 100 FROM shop.orders"),
    ("spark", "SELECT status, COUNT(*), SUM(amount) FROM shop.orders GROUP BY status"),
    ("spark", "SELECT o.id, c.id, o.amount AS amt FROM shop.orders o JOIN shop.customers c ON o.customer_id = c.id ORDER BY amt DESC, o.id"),
    ("spark", "SELECT UPPER(status) AS status, COUNT(*) AS n FROM shop.orders GROUP BY status"),
    ("spark", "SELECT id, amount FROM shop.orders QUALIFY ROW_NUMBER() OVER (PARTITION BY status ORDER BY id) = 1"),
    ("spark", "WITH a AS (SELECT customer_id, amount FROM shop.orders WHERE amount IS NOT NULL), "
              "b AS (SELECT customer_id, SUM(amount) AS s FROM a GROUP BY customer_id) "
              "SELECT b.customer_id, b.s, c.name FROM b LEFT JOIN shop.customers c ON b.customer_id = c.id"),
    ("spark", "SELECT id FROM shop.customers WHERE id NOT IN (SELECT customer_id FROM shop.orders WHERE customer_id IS NOT NULL)"),
    ("spark", "SELECT id, (SELECT MAX(amount) FROM shop.orders) AS mx FROM shop.customers"),
    ("spark", "SELECT DISTINCT region, name FROM shop.customers ORDER BY name"),
    ("spark", "SELECT id, name FROM shop.customers WHERE name = 'O''Brien' OR name LIKE '%a%'"),
    ("spark", "SELECT id, RANK() OVER (ORDER BY amount DESC) AS r, LAG(amount) OVER (ORDER BY id) AS prev, "
              "DENSE_RANK() OVER (PARTITION BY status ORDER BY order_date) AS dr FROM shop.orders"),
    ("spark", "SELECT customer_id FROM shop.orders GROUP BY customer_id HAVING SUM(amount) > 100 AND COUNT(*) >= 2"),
    ("spark", "SELECT customer_id, COUNT(DISTINCT status, order_date) AS combos, SUM(DISTINCT amount) AS sd FROM shop.orders GROUP BY customer_id"),
    ("spark", "SELECT id, s FROM shop.orders LATERAL VIEW explode(split(status, 'a')) t AS s"),
    ("spark", "SELECT c.region, SUM(o.amount) / COUNT(o.id) AS avg_order FROM shop.customers c LEFT JOIN shop.orders o "
              "ON c.id = o.customer_id AND o.status <> 'cancelled' GROUP BY c.region"),
    ("spark", "SELECT * FROM shop.orders o JOIN shop.customers c USING (id)"),
    ("spark", "SELECT o.*, c.name FROM shop.orders o JOIN shop.customers c ON o.customer_id = c.id"),
    ("spark", "SELECT region, AVG(id) FROM shop.customers GROUP BY region ORDER BY 2 DESC NULLS LAST, 1"),
    # other source engines: converted to Spark SQL first, then to DataFrame code
    ("postgres", "SELECT customer_id, STRING_AGG(status, ',') AS sts, COUNT(*) FILTER (WHERE amount > 50) AS big FROM shop.orders GROUP BY customer_id"),
    ("tsql", "SELECT TOP 3 id, ISNULL(note, '-') AS note FROM shop.orders ORDER BY id DESC"),
    ("snowflake", "SELECT id, IFF(amount > 100, 'hi', 'lo') AS band, DATEADD(day, 7, order_date) AS due FROM shop.orders"),
    ("oracle", "SELECT id, NVL(note, 'x') AS n, DECODE(status, 'paid', 1, 0) AS p FROM shop.orders"),
    ("bigquery", "SELECT customer_id, COUNTIF(status = 'paid') AS paid FROM shop.orders GROUP BY customer_id"),
    ("mysql", "SELECT id, IFNULL(note, 'none') AS n, CONCAT(status, '-', id) AS tag FROM shop.orders WHERE amount > 10 LIMIT 5"),
]


@pytest.fixture(scope="module")
def spark(tmp_path_factory):
    if pyspark is None:
        pytest.skip("pyspark is not installed")
    from pyspark.sql import SparkSession
    s = (SparkSession.builder.master("local[1]").appName("shiftproof-df-tests")
         .config("spark.sql.shuffle.partitions", "1").config("spark.ui.enabled", "false")
         .config("spark.sql.warehouse.dir", str(tmp_path_factory.mktemp("warehouse"))).getOrCreate())
    s.sql("CREATE DATABASE IF NOT EXISTS shop")
    s.createDataFrame(ORDERS, "id INT, customer_id INT, order_date STRING, amount DOUBLE, status STRING, note STRING") \
        .selectExpr("id", "customer_id", "CAST(order_date AS DATE) AS order_date", "CAST(amount AS DECIMAL(10,2)) AS amount", "status", "note") \
        .write.mode("overwrite").saveAsTable("shop.orders")
    s.createDataFrame(CUSTOMERS, "id INT, name STRING, region STRING").write.mode("overwrite").saveAsTable("shop.customers")
    yield s
    s.stop()


def _rows(df, ordered):
    rows = [tuple(r) for r in df.collect()]
    return rows if ordered else sorted(rows, key=repr)


@pytest.mark.parametrize("source,sql", QUERIES, ids=[f"{i}-{q[0]}" for i, q in enumerate(QUERIES)])
def test_dataframe_matches_sql_on_spark(spark, source, sql):
    view = f"CREATE VIEW shop.q AS {sql}"
    r = conv(view, source=source, mode="tempviews")
    it = r["items"][0]
    assert it["kind"] != "error", it["findings"]
    code = script(r)
    kept = "# Kept as Spark SQL" in code
    expected = spark.sql(it["select_sql"])
    body = code.replace("spark.stop()", "")
    body = body.replace('spark = SparkSession.builder.appName("shiftproof").enableHiveSupport().getOrCreate()', "")
    argv = sys.argv
    sys.argv = ["job.py"]
    try:
        exec(compile(body, "job.py", "exec"), {"spark": spark, "__name__": "job"})
    finally:
        sys.argv = argv
    got = spark.table("shop__q")
    ordered = " ORDER BY " in sql.upper() and " LIMIT " not in sql.upper() or sql.upper().startswith("SELECT TOP")
    assert expected.columns == got.columns, code
    assert _rows(expected, ordered) == _rows(got, ordered), code
    if not kept:
        assert "spark.sql(" not in code.split("# shop.q", 1)[1], code


def test_most_queries_are_dataframe_code():
    """The point of the target: most queries come out as DataFrame calls, not spark.sql."""
    kept = 0
    for source, sql in QUERIES:
        code = script(conv(f"CREATE VIEW shop.q AS {sql}", source=source))
        kept += "# Kept as Spark SQL" in code
    # kept on purpose: QUALIFY, NOT IN (SELECT), a scalar subquery, LATERAL VIEW, GROUP BY an alias name
    assert kept <= 5 and kept <= len(QUERIES) // 8, kept


def test_insert_select_writes_with_insert_into(spark):
    spark.sql("CREATE TABLE IF NOT EXISTS shop.paid (id INT, amount DECIMAL(10,2)) USING parquet")
    spark.sql("TRUNCATE TABLE shop.paid")
    r = conv("INSERT INTO shop.paid SELECT id, amount FROM shop.orders WHERE status = 'paid'", mode="tempviews")
    code = script(r)
    assert "write.insertInto('shop.paid', overwrite=False)" in code
    body = code.replace("spark.stop()", "").replace('spark = SparkSession.builder.appName("shiftproof").enableHiveSupport().getOrCreate()', "")
    argv, sys.argv = sys.argv, ["job.py"]
    try:
        exec(compile(body, "job.py", "exec"), {"spark": spark, "__name__": "job"})
    finally:
        sys.argv = argv
    assert spark.table("shop.paid").count() == spark.sql("SELECT * FROM shop.orders WHERE status = 'paid'").count()


def test_project_and_cli_accept_pyspark(tmp_path):
    files = [{"path": "a.sql", "text": "CREATE VIEW a AS SELECT x, SUM(y) AS s FROM t GROUP BY x;"},
             {"path": "b.sql", "text": "CREATE VIEW b AS SELECT x FROM a WHERE s > 1;"}]
    r = json.loads(shiftproof.convert_project(json.dumps(files), json.dumps({"source": "snowflake", "target": "pyspark"})))
    assert r["target"] == "pyspark" and any(f["path"] == "output/shiftproof_job.py" for f in r["files"])
    import subprocess
    (tmp_path / "q.sql").write_text("CREATE VIEW v AS SELECT a FROM t WHERE b = 1;")
    cli = os.path.join(os.path.dirname(__file__), "..", "engine", "cli.py")
    out = subprocess.run([sys.executable, cli, "convert", str(tmp_path / "q.sql"), "--from", "postgres", "--to", "pyspark", "--out", str(tmp_path / "out")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr + out.stdout
    assert "F.col('b')" in (tmp_path / "out" / "shiftproof_job.py").read_text()

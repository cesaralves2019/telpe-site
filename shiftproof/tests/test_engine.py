"""Tests for the Shiftproof engine. Run: python3 -m pytest shiftproof/tests -q  (needs sqlglot==30.40.0)"""
import ast
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import shiftproof  # noqa: E402


def run(sql, **opts):
    opts.setdefault("source", "athena")
    opts.setdefault("target", "spark")
    return json.loads(shiftproof.convert(sql, json.dumps(opts)))


def codes(item):
    return [f["code"] for f in item["findings"]]


def test_single_view_basic():
    r = run("CREATE OR REPLACE VIEW sales.v AS SELECT id, json_extract_scalar(p, '$.a') AS a FROM sales.orders")
    it = r["items"][0]
    assert it["name"] == "sales.v" and it["kind"] == "view"
    assert "GET_JSON_OBJECT" in it["select_sql"]
    assert it["deps"] == ["sales.orders"]
    assert r["order"] == ["sales.v"]


def test_semicolons_in_strings_and_comments():
    sql = "-- a; comment\nCREATE VIEW a AS SELECT 'x;y' AS s FROM t;\n/* ; */\nCREATE VIEW b AS SELECT 1 AS n FROM t;"
    r = run(sql)
    assert [i["name"] for i in r["items"]] == ["a", "b"]
    assert "'x;y'" in r["items"][0]["select_sql"]
    assert r["items"][1]["line"] == 3  # the line where the chunk starts (its comment)


def test_integer_division():
    it = run("SELECT 7/2 AS x, a/b AS y, a/2.0 AS z, CAST(a AS double)/b AS w FROM t")["items"][0]
    assert "7 DIV 2" in it["select_sql"]
    assert codes(it).count("int_div_literal") == 1
    assert codes(it).count("int_div") == 1  # only a/b


def test_nulls_order_added():
    it = run("CREATE VIEW v AS SELECT a FROM t ORDER BY a")["items"][0]
    assert "NULLS LAST" in it["select_sql"]
    assert "nulls_order" in codes(it)


def test_array_agg_order_kept():
    it = run("SELECT k, array_agg(x ORDER BY y DESC) AS xs FROM t GROUP BY k")["items"][0]
    s = it["select_sql"].upper()
    assert "COLLECT_LIST" in s and "ARRAY_SORT" in s and "REVERSE" in s and "TRANSFORM" in s
    assert "array_agg_order" in codes(it)


def test_catalog_prefix_removed():
    it = run('CREATE VIEW "AwsDataCatalog"."db"."v" AS SELECT * FROM "AwsDataCatalog"."db"."t"')["items"][0]
    assert it["name"] == "db.v"
    assert "awsdatacatalog" not in it["select_sql"].lower()
    assert it["deps"] == ["db.t"]


def test_function_rewrites_and_unknowns():
    it = run("SELECT url_extract_host(u), url_extract_parameter(u, 'q'), map_agg(k, v), zip(a, b), "
             "geometric_mean(x), my_udf(x), checksum(x) FROM t GROUP BY u")["items"][0]
    s = it["select_sql"].upper()
    assert "PARSE_URL(U, 'HOST')" in s and "PARSE_URL(U, 'QUERY', 'Q')" in s
    assert "MAP_FROM_ENTRIES(COLLECT_LIST(STRUCT(K, V)))" in s
    assert "ARRAYS_ZIP(A, B)" in s and "EXP(AVG(LN(X)))" in s
    unknown = [f for f in it["findings"] if f["code"] == "unknown_function"]
    assert {f["en"].split("(")[0] for f in unknown} == {"my_udf", "checksum"}
    assert all(f["pt"] for f in unknown)


def test_semantic_warnings():
    it = run("SELECT CAST(x AS integer), arr[1], m['k'], regexp_extract(s, '\\d+'), json_extract(j, '$.a'), "
             "approx_distinct(x), date_diff('day', a, b), date_parse(s, '%Y-%m-%d') FROM t "
             "CROSS JOIN UNNEST(arr) WITH ORDINALITY AS u(e, n)")["items"][0]
    c = set(codes(it))
    for expected in ("cast_strict_to_lenient", "array_index", "map_subscript", "regexp_group", "json_extract",
                     "approx", "datediff_version", "ordinality", "datetime_pattern"):
        assert expected in c, expected
    assert "arr[0]" in it["select_sql"]


def test_parse_error_isolated():
    r = run("CREATE VIEW ok AS SELECT 1 AS a FROM t; SELECT FROM WHERE (; CREATE VIEW ok2 AS SELECT 2 AS b FROM t")
    kinds = [i["kind"] for i in r["items"]]
    assert kinds == ["view", "error", "view"]
    assert r["counts"]["error"] == 1


def test_dependency_order_and_job():
    sql = """
    CREATE VIEW mart.c AS SELECT * FROM mart.b JOIN mart.a USING (id);
    CREATE VIEW mart.b AS SELECT id, n FROM mart.a;
    CREATE VIEW mart.a AS SELECT id, 1 AS n FROM raw.events;
    """
    r = run(sql, mode="materialize", target_db="analytics", s3_path="s3://bucket/wh")
    assert r["order"] == ["mart.a", "mart.b", "mart.c"]
    job = r["files"][0]["content"]
    ast.parse(job)  # valid Python
    assert "mart__a" in job and "saveAsTable" in job and "TARGET_DATABASE" in job
    # c reads the temp views of a and b, not the catalog tables
    c_sql = job.split('("mart.c"')[1]
    assert "mart__b" in c_sql and "mart__a" in c_sql
    assert "raw.events" in job


def test_temp_view_mode_and_cycle():
    r = run("CREATE VIEW a AS SELECT * FROM b; CREATE VIEW b AS SELECT * FROM a", mode="tempviews", output="glue")
    assert any(f["code"] == "cycle" for f in r["batch_findings"])
    ast.parse(r["files"][0]["content"])
    assert "saveAsTable" not in r["files"][0]["content"]


def test_limit():
    sql = ";".join(f"CREATE VIEW v{i} AS SELECT {i} AS n FROM t" for i in range(5))
    r = run(sql, limit=3)
    assert r["truncated"] and r["total_statements"] == 5 and len(r["items"]) == 3


def test_ctas_properties_dropped():
    it = run("CREATE TABLE db.t2 WITH (format='PARQUET', external_location='s3://x/') AS SELECT a FROM db.t")["items"][0]
    assert it["kind"] == "table" and "ctas" in codes(it)
    assert "external_location" not in it["target_sql"].lower()


def test_plain_query_and_empty():
    r = run("SELECT 1")
    assert r["items"][0]["name"] == "query_1" and "not_a_view" in codes(r["items"][0])
    assert run("   -- nothing\n")["items"] == []


def test_triple_quotes_in_sql_are_safe():
    r = run("CREATE VIEW v AS SELECT 'a\"\"\"b' AS s FROM t")
    ast.parse(r["files"][0]["content"])


# ---------------------------------------------------------------- other engines and outputs

def test_spark_to_athena():
    r = run("CREATE VIEW db.v AS SELECT get_json_object(j, '$.a') AS a, a / b AS r, CAST(x AS INT) AS n, posexplode(arr) FROM db.t",
            source="spark", target="athena", output="sql")
    it = r["items"][0]
    assert "JSON_EXTRACT_SCALAR" in it["select_sql"]
    c = codes(it)
    assert "json_scalar" in c and "div_to_typed" in c and "cast_lenient_to_strict" in c and "explode_emulated" in c
    assert r["outputs"][0] == "athena_deploy"
    assert r["files"][0]["path"].endswith(".sql") and "CREATE VIEW db.v" in r["files"][0]["content"]


def test_snowflake_to_databricks_within_group():
    it = run("SELECT k, ARRAY_AGG(x) WITHIN GROUP (ORDER BY y DESC) AS xs FROM db.sch.t GROUP BY k",
             source="snowflake", target="databricks")["items"][0]
    s = it["select_sql"].upper()
    assert "WITHIN GROUP" not in s and "ARRAY_SORT" in s and "REVERSE" in s
    assert "array_agg_order" in codes(it)


def test_spark_to_glue_same_family():
    r = run("CREATE OR REPLACE VIEW db.v AS SELECT id FROM db.t", source="spark", target="spark", output="glue")
    assert r["items"][0]["findings"] == []
    ast.parse(r["files"][0]["content"])
    assert "GlueContext" in r["files"][0]["content"]


def test_pyspark_script_extraction():
    code = """
import sys
from awsglue.context import GlueContext
src = glueContext.create_dynamic_frame.from_catalog(database="raw", table_name="events")
orders = spark.sql(\"\"\"
    SELECT id, amount / 100 AS amount FROM raw.orders WHERE dt = '{day}'
\"\"\")
orders.createOrReplaceTempView("orders_clean")
q = "SELECT id, count(*) AS n FROM orders_clean GROUP BY id"
daily = spark.sql(q)
top = spark.sql(f"SELECT * FROM {db}.daily LIMIT 10")
agg = daily.groupBy("id").agg({"n": "sum"}).withColumn("x", 1)
"""
    r = run(code, source="pyspark", target="athena", output="sql")
    names = [i["name"] for i in r["items"]]
    assert names == ["orders_clean", "daily", "top"]
    assert r["order"].index("orders_clean") < r["order"].index("daily")
    bc = [f["code"] for f in r["batch_findings"]]
    assert "py_dataframe" in bc and "py_catalog" in bc
    top = r["items"][2]
    assert "py_fstring" in codes(top) and "{{ db }}" in top["target_sql"]
    assert "CREATE OR REPLACE VIEW" in r["files"][0]["content"]


def test_pyspark_to_glue_keeps_fstring():
    code = 'df = spark.sql(f"SELECT * FROM {db}.t WHERE d = 1")\ndf.createOrReplaceTempView("v")\n'
    r = run(code, source="pyspark", target="spark", output="glue")
    job = r["files"][0]["content"]
    ast.parse(job)
    assert "{db}" in job and "db = None" in job


def test_pyspark_bad_and_empty():
    assert any(f["code"] == "py_syntax" for f in run("def (:", source="pyspark")["batch_findings"])
    assert any(f["code"] == "py_nosql" for f in run("x = 1", source="pyspark")["batch_findings"])


def test_dbt_output():
    sql = "CREATE VIEW mart.a AS SELECT id FROM raw.events e; CREATE VIEW mart.b AS SELECT x.id FROM mart.a x JOIN raw.users u ON u.id = x.id"
    r = run(sql, source="athena", target="snowflake", output="dbt")
    files = {f["path"]: f["content"] for f in r["files"]}
    assert set(files) == {"models/a.sql", "models/b.sql", "models/sources.yml"}
    assert "{{ ref('a') }} AS x" in files["models/b.sql"]
    assert "{{ source('raw', 'users') }}" in files["models/b.sql"]
    assert "events" in files["models/sources.yml"] and "users" in files["models/sources.yml"]


def test_databricks_notebook_and_pyspark_script():
    r = run("CREATE VIEW db.v AS SELECT 1 AS n FROM db.t", target="databricks", output="databricks")
    assert r["files"][0]["content"].startswith("-- Databricks notebook source") and "COMMAND ----------" in r["files"][0]["content"]
    r = run("CREATE VIEW db.v AS SELECT 1 AS n FROM db.t", target="spark", output="pyspark")
    ast.parse(r["files"][0]["content"])
    assert "SparkSession" in r["files"][0]["content"]


def test_athena_deploy_script():
    r = run("CREATE VIEW db.v AS SELECT 1 AS n FROM db.t", source="spark", target="athena", output="athena_deploy")
    ast.parse(r["files"][0]["content"])
    assert "start_query_execution" in r["files"][0]["content"]


def test_unavailable_output_falls_back():
    r = run("SELECT 1", source="spark", target="bigquery", output="glue")
    assert r["output"] == "sql"


def test_passthrough_and_unsupported_on_other_targets():
    it = run("SELECT my_udf(x), map_from_entries(m) FROM t", source="spark", target="postgres")["items"][0]
    c = codes(it)
    assert "passthrough_function" in c and "unsupported" in c


def test_all_pairs_do_not_crash():
    sql = "CREATE VIEW v AS SELECT a, COUNT(*) AS n, SUM(b) / 2 AS h FROM s.t WHERE c > 1 GROUP BY a ORDER BY n DESC"
    for src in shiftproof.DIALECTS:
        for dst in shiftproof.DIALECTS:
            r = run(sql, source=src, target=dst)
            assert r["items"][0]["kind"] in ("view", "error"), (src, dst)
            assert r["items"][0]["kind"] == "view", (src, dst, r["items"][0].get("error"))


# ---------------------------------------------------------------- legacy, procedures, assessment

def test_procedures_kept_whole_and_flagged():
    sql = """CREATE OR REPLACE PROCEDURE bump(p_id NUMBER) IS
  v NUMBER;
BEGIN
  SELECT x INTO v FROM t WHERE id = p_id;
  IF v > 0 THEN UPDATE t SET x = CASE WHEN x > 1 THEN 1 ELSE 2 END WHERE id = p_id; END IF;
END;
/
CREATE VIEW v1 AS SELECT NVL(a, 0) AS a FROM t;"""
    r = run(sql, source="oracle", target="postgres")
    kinds = [(it["kind"], it["name"]) for it in r["items"]]
    assert kinds == [("procedure", "bump"), ("view", "v1")]
    assert codes(r["items"][0]) == ["procedural"]
    assert r["order"] == ["v1"]


def test_tsql_go_separator_and_procedure_without_begin():
    sql = "CREATE PROC dbo.p2 AS\n  SET NOCOUNT ON;\n  SELECT 2;\nGO\nCREATE VIEW dbo.v AS SELECT ISNULL(a, 0) AS a FROM t\nGO\n"
    r = run(sql, source="tsql", target="databricks")
    assert [it["kind"] for it in r["items"]] == ["procedure", "view"]
    assert "COALESCE(a, 0)" in r["items"][1]["target_sql"]


def test_postgres_dollar_quoted_function_is_one_statement():
    sql = "CREATE FUNCTION add1(x int) RETURNS int AS $$ BEGIN RETURN x + 1; END; $$ LANGUAGE plpgsql;\nCREATE VIEW v AS SELECT add1(a) AS b FROM t;"
    r = run(sql, source="postgres", target="snowflake")
    assert [it["kind"] for it in r["items"]] == ["procedure", "view"]


def test_teradata_bteq_and_functions():
    sql = ".LOGON x/y,;\nSEL ZEROIFNULL(a) AS a, NULLIFZERO(b) AS b FROM db.t WHERE d > CURRENT_DATE - 7;\n.QUIT 0;"
    r = run(sql, source="teradata", target="postgres")
    assert [f["code"] for f in r["batch_findings"]] == ["bteq"]
    it = r["items"][0]
    assert it["line"] == 2
    assert "COALESCE(a, 0)" in it["target_sql"] and "NULLIF(b, 0)" in it["target_sql"]
    assert "td_date_int" in codes(it) and "rewritten_function" in codes(it)


def test_teradata_is_a_target_too():
    r = run("CREATE VIEW s.v AS SELECT a FROM s.t LIMIT 5", source="postgres", target="teradata")
    assert "TOP 5" in r["items"][0]["target_sql"]


def test_db2_normalisation():
    r = run("SELECT DECIMAL(a, 9, 2), INTEGER(b), CURRENT DATE - 3 MONTHS FROM s.t WITH UR", source="db2", target="snowflake")
    it = r["items"][0]
    for code in ("db2_decimal", "db2_cast_fn", "db2_duration", "db2_isolation"):
        assert code in codes(it)
    assert "CAST(a AS DECIMAL(9, 2))" in it["target_sql"] and "WITH UR" not in it["target_sql"]


def test_cobol_rebuild_fits_area_b_and_keeps_controls():
    src = open(os.path.join(os.path.dirname(__file__), "fixtures", "cobol_to_oracle.cbl")).read()
    r = run(src, source="cobol", target="oracle", output="cobol", filename="acct.cbl")
    assert r["output"] == "cobol" and r["files"][0]["path"] == "acct.cbl"
    out = r["files"][0]["content"]
    assert max(len(l) for l in out.splitlines()) <= 72
    assert "EXEC SQL OPEN C-ACCT END-EXEC." in out and "EXEC SQL INCLUDE SQLCA END-EXEC." in out
    assert "INTO :WS-BALANCE" in out and "WITH UR" not in out
    assert out.count("END-EXEC") == src.count("END-EXEC")
    # every original non-SQL line survives
    for line in src.splitlines():
        if "SQL" not in line and line[6:7] != "*" and not line[7:].strip().startswith(("SELECT", "FROM", "WHERE", "AND", "FETCH", "FOR", "DECLARE", "INTO", "UPDATE", "SET", ":", "END-EXEC", "WITH")):
            assert line in out, line


def test_cobol_free_format_and_no_sql():
    r = run("       IDENTIFICATION DIVISION.\n       PROCEDURE DIVISION.\n           STOP RUN.", source="cobol", target="postgres")
    assert [f["code"] for f in r["batch_findings"]] == ["cobol_none"] and r["files"] == []
    free = "PROCEDURE DIVISION.\n  EXEC SQL SELECT NAME INTO :W-NAME FROM CUST WHERE ID = :W-ID END-EXEC.\n  STOP RUN."
    r = run(free, source="cobol", target="postgres", output="cobol")
    assert "INTO :W-NAME FROM CUST WHERE ID = :W-ID" in r["files"][0]["content"]


def test_assessment_ignores_free_limit_and_scores():
    sql = ";\n".join(f"CREATE VIEW s.v{i} AS SELECT a / b AS x FROM s.t" for i in range(6))
    sql += ";\nCREATE PROCEDURE p AS BEGIN SELECT 1; END"
    r = run(sql, source="tsql", target="spark", output="assessment", limit=3)
    assert not r["truncated"] and len(r["items"]) == 7
    md, csv = r["files"][0]["content"], r["files"][1]["content"]
    assert "Readiness score" in md and "| Statements | 7 |" in md
    assert csv.splitlines()[0].startswith("name,kind,line") and len(csv.strip().splitlines()) == 8
    pt = run(sql, source="tsql", target="spark", output="assessment", lang="pt")["files"][0]["content"]
    assert "Prontidão" in pt


def test_assessment_and_cobol_outputs_listed():
    assert shiftproof.outputs_for("snowflake")[-1] == "assessment"
    assert shiftproof.outputs_for("oracle", "cobol") == ["cobol", "sql", "assessment", "parity"]


def test_dbt_output_survives_sql_the_target_cannot_read_back():
    # found by trying every source, target and output: tsql has no array index, so the
    # converted SELECT cannot be parsed again; the dbt model must still be written
    import json as _j
    import shiftproof as _S
    sql = "CREATE VIEW v AS SELECT tags[0] AS first_tag, COUNT(*) AS n FROM web.hits GROUP BY 1"
    r = _j.loads(_S.convert(sql, _j.dumps({"source": "athena", "target": "tsql", "output": "dbt"})))
    assert any(f["path"].startswith("models/") for f in r["files"])


def test_engine_names_people_type_work_and_unknown_ones_fail_loudly():
    r = json.loads(shiftproof.convert("SELECT TOP 5 a FROM t", json.dumps({"source": "sqlserver", "target": "postgresql"})))
    assert r["source"] == "tsql" and r["target"] == "postgres" and "LIMIT 5" in r["items"][0]["target_sql"]
    try:
        shiftproof.convert("SELECT 1", json.dumps({"source": "sybase", "target": "spark"}))
        raise AssertionError("no error")
    except ValueError as e:
        assert "unknown source engine 'sybase'" in str(e)


def test_not_a_view_is_said_once_per_run():
    r = json.loads(shiftproof.convert("SELECT 1 AS a; SELECT 2 AS b; SELECT 3 AS c", json.dumps({"source": "postgres", "target": "spark"})))
    assert sum(1 for it in r["items"] for f in it["findings"] if f["code"] == "not_a_view") == 1

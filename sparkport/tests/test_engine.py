"""Tests for the SparkPort engine. Run: python3 -m pytest sparkport/tests -q  (needs sqlglot==30.40.0)"""
import ast
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import sparkport  # noqa: E402


def run(sql, **opts):
    return json.loads(sparkport.convert(sql, json.dumps(opts)))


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
    for expected in ("cast_semantics", "array_index", "map_subscript", "regexp_group", "json_extract",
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
    job = r["job_py"]
    ast.parse(job)  # valid Python
    assert "mart__a" in job and "saveAsTable" in job and "TARGET_DATABASE" in job
    # c reads the temp views of a and b, not the catalog tables
    c_sql = job.split('("mart.c"')[1]
    assert "mart__b" in c_sql and "mart__a" in c_sql
    assert "raw.events" in job


def test_temp_view_mode_and_cycle():
    r = run("CREATE VIEW a AS SELECT * FROM b; CREATE VIEW b AS SELECT * FROM a", mode="tempviews")
    assert any(f["code"] == "cycle" for f in r["batch_findings"])
    ast.parse(r["job_py"])
    assert "saveAsTable" not in r["job_py"]


def test_limit():
    sql = ";".join(f"CREATE VIEW v{i} AS SELECT {i} AS n FROM t" for i in range(5))
    r = run(sql, limit=3)
    assert r["truncated"] and r["total_statements"] == 5 and len(r["items"]) == 3


def test_ctas_properties_dropped():
    it = run("CREATE TABLE db.t2 WITH (format='PARQUET', external_location='s3://x/') AS SELECT a FROM db.t")["items"][0]
    assert it["kind"] == "table" and "ctas" in codes(it)
    assert "external_location" not in it["spark_sql"].lower()


def test_plain_query_and_empty():
    r = run("SELECT 1")
    assert r["items"][0]["name"] == "query_1" and "not_a_view" in codes(r["items"][0])
    assert run("   -- nothing\n")["items"] == []


def test_triple_quotes_in_sql_are_safe():
    r = run("CREATE VIEW v AS SELECT 'a\"\"\"b' AS s FROM t")
    ast.parse(r["job_py"])

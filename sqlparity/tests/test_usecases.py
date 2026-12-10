"""Real-world use cases, one fixture per route (fixtures/<source>_to_<target>.sql|.py).

Each fixture must convert without errors, re-parse on the target engine, and show
the dialect-specific rewrite that makes the route worth doing.
"""
import json
import os
import sys

import pytest
import sqlglot

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import sqlparity  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")

# route -> (strings that must appear in the converted SQL, finding codes that must be raised)
EXPECT = {
    "snowflake_to_databricks": (["QUALIFY", "IF(amount > 100", "DECIMAL(10, 2)"], ["nulls_order"]),
    "bigquery_to_snowflake": (['IFF(COUNT(DISTINCT user_id) <> 0', "FLATTEN(", "DATE_TRUNC('MONTH'"], ["unsupported"]),
    "redshift_to_bigquery": (["DATE_DIFF(", "STRING_AGG(item", "CURRENT_TIMESTAMP()"], []),
    "tsql_to_postgres": (["LIMIT 10", "COALESCE(SUM(o.total), 0)", "LENGTH("], ["nulls_order"]),
    "oracle_to_postgres": (["CASE WHEN status = 'A'", "COALESCE(commission_pct, 0)", "CURRENT_TIMESTAMP"], []),
    "mysql_to_postgres": (["TO_CHAR(", "'YYYY-MM'", "STRING_AGG(DISTINCT plan"], ["datetime_pattern"]),
    "hive_to_trino": (["CROSS JOIN UNNEST(tags)", "CARDINALITY(", "'%Y-%m-%d'"], ["explode_emulated"]),
    "postgres_to_duckdb": (["CAST(created_at AS DATE)", "LISTAGG(role"], []),
    "trino_to_spark": (["PARSE_URL(url, 'HOST')", "APPROX_COUNT_DISTINCT", "'yyyy-MM-dd'", "GET_JSON_OBJECT"],
                       ["rewritten_function", "approx", "datetime_pattern", "array_index", "json_extract"]),
    "pyspark_to_databricks": (["FROM orders_region", "'{{ region }}'"], ["py_fstring"]),
}


def fixtures():
    return sorted(f for f in os.listdir(FIX) if not f.startswith("."))


def route(fname):
    src, dst = os.path.splitext(fname)[0].split("_to_")
    return src, dst


def convert(fname, output="sql"):
    src, dst = route(fname)
    text = open(os.path.join(FIX, fname), encoding="utf-8").read()
    return json.loads(sqlparity.convert(text, json.dumps({"source": src, "target": dst, "output": output})))


def test_every_fixture_has_expectations():
    assert {os.path.splitext(f)[0] for f in fixtures()} == set(EXPECT)


@pytest.mark.parametrize("fname", fixtures())
def test_fixture_converts_and_reparses(fname):
    src, dst = route(fname)
    r = convert(fname)
    assert r["counts"]["error"] == 0, r["items"]
    must, want_codes = EXPECT[os.path.splitext(fname)[0]]
    sql = "\n".join(it["target_sql"] for it in r["items"])
    for s in must:
        assert s in sql, f"{s!r} missing from {fname}:\n{sql}"
    got = {f["code"] for it in r["items"] for f in it["findings"]}
    assert set(want_codes) <= got, (want_codes, got)
    for it in r["items"]:
        sqlglot.parse(it["target_sql"].replace("{{ region }}", "eu"), read=dst)


@pytest.mark.parametrize("fname", fixtures())
def test_fixture_every_output(fname):
    src, dst = route(fname)
    for out in sqlparity.outputs_for(dst):
        r = convert(fname, out)
        assert r["output"] == out
        assert r["files"] and all(f["content"].strip() for f in r["files"])
        for f in r["files"]:
            if f["path"].endswith(".py"):
                compile(f["content"], f["path"], "exec")


@pytest.mark.parametrize("fname", fixtures())
def test_fixture_parity_checks_run_on_both_sides(fname):
    src, dst = route(fname)
    r = convert(fname, "parity")
    text = r["files"][0]["content"]
    assert r["files"][0]["path"] == "sqlparity_checks.sql"
    body = "\n".join(l for l in text.splitlines() if not l.startswith("--"))
    stmts = [t for _, t in sqlparity.split_statements(body.replace("{{ region }}", "eu"), dst)]
    # one fingerprint per object on each engine: source first, then target
    assert len(stmts) == 2 * len(r["items"])
    read_src = dst if src == sqlparity.PYSPARK else src
    for i, stmt in enumerate(stmts):
        sqlglot.parse_one(stmt, read=read_src if i % 2 == 0 else dst)
    assert "row_count" in text
    for it in r["items"]:
        assert f"-- ==== {it['name']}" in text

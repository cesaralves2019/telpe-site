"""Real-world use cases, one fixture per route (fixtures/<source>_to_<target>.sql|.py).

Each fixture must convert without errors, re-parse on the target engine, and show
the dialect-specific rewrite that makes the route worth doing.
"""
import json
import os
import re
import sys

import pytest
import sqlglot

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import shiftproof  # noqa: E402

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
    # legacy
    "cobol_to_oracle": (["COALESCE(BALANCE, 0)", "INTERVAL '30' DAY", "AS NUMBER(15, 2)", ":WS-BRANCH"],
                        ["cobol_host_vars", "db2_duration", "db2_decimal", "db2_isolation", "cobol_into", "db2_char"]),
    "teradata_to_snowflake": (["QUALIFY", "ZEROIFNULL(t.fee)"], ["td_date_int", "not_portable"]),
    "db2_to_postgres": (["COALESCE(L.PAID, 0)", "CAST(L.BALANCE * 1.05 AS DECIMAL(15, 2))", "INTERVAL '90 DAY'", "CURRENT_TIMESTAMP"],
                        ["db2_duration", "db2_decimal", "db2_dummy", "db2_isolation"]),
    "tsql_to_databricks": (["COALESCE(limit_amt, 0)"], ["procedural"]),
}
BATCH = {"cobol_to_oracle": ["cobol_blocks", "cobol_sqlcode", "cobol_precompiler"], "teradata_to_snowflake": ["bteq"]}


def fixtures():
    return sorted(f for f in os.listdir(FIX) if not f.startswith("."))


def route(fname):
    src, dst = os.path.splitext(fname)[0].split("_to_")
    return src, dst


def convert(fname, output="sql"):
    src, dst = route(fname)
    text = open(os.path.join(FIX, fname), encoding="utf-8").read()
    return json.loads(shiftproof.convert(text, json.dumps({"source": src, "target": dst, "output": output})))


def test_every_fixture_has_expectations():
    assert {os.path.splitext(f)[0] for f in fixtures()} == set(EXPECT)


@pytest.mark.parametrize("fname", fixtures())
def test_fixture_converts_and_reparses(fname):
    src, dst = route(fname)
    r = convert(fname, "sql")
    key = os.path.splitext(fname)[0]
    must, want_codes = EXPECT[key]
    errors = [f["code"] for it in r["items"] for f in it["findings"] if f["level"] == "error"]
    assert set(errors) <= {"procedural"}, errors
    sql = "\n".join(it["target_sql"] for it in r["items"] if it["kind"] not in ("procedure", "command"))
    for s in must:
        assert s in sql, f"{s!r} missing from {fname}:\n{sql}"
    got = {f["code"] for it in r["items"] for f in it["findings"]}
    assert set(want_codes) <= got, (want_codes, got)
    assert set(BATCH.get(key, [])) <= {f["code"] for f in r["batch_findings"]}
    for it in r["items"]:
        if it["kind"] in ("procedure", "command"):
            continue
        sqlglot.parse(re.sub(r":[A-Z][\w-]*", "1", it["target_sql"]).replace("{{ region }}", "eu"), read=dst)


@pytest.mark.parametrize("fname", fixtures())
def test_fixture_every_output(fname):
    src, dst = route(fname)
    for out in shiftproof.outputs_for(dst, src):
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
    assert r["files"][0]["path"] == "shiftproof_checks.sql"
    body = "\n".join(l for l in text.splitlines() if not l.startswith("--"))
    stmts = [t for _, t in shiftproof.split_statements(re.sub(r":[A-Z][\w-]*", "1", body).replace("{{ region }}", "eu"), dst)]
    # one fingerprint per object on each engine: source first, then target
    live = [it for it in r["items"] if it["kind"] not in ("procedure", "command", "error")]
    assert len(stmts) == 2 * text.count("-- ==== ")
    read_src = dst if src == shiftproof.PYSPARK else shiftproof.PARSE_AS.get(src, src)
    for i, stmt in enumerate(stmts):
        sqlglot.parse_one(stmt, read=read_src if i % 2 == 0 else dst)
    assert "row_count" in text
    for it in live:
        assert f"-- ==== {it['name']}" in text or f"-- {it['name']}: not a query" in text

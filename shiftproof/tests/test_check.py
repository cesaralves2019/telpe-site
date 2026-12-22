"""The last look at every converted statement: nothing the target would refuse leaves as clean or fixed."""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "engine"), os.path.join(HERE, "..", "tools")]
import check  # noqa: E402
import prepare  # noqa: E402
import route_probes  # noqa: E402
import shiftproof as S  # noqa: E402


def one(sql, src, dst):
    return json.loads(S.convert(sql, json.dumps({"source": src, "target": dst, "output": "sql"})))["items"][0]


def problems(sql, src, dst, source=""):
    return [code for code, _ in check.problems(sql, src, dst, source)]


@pytest.mark.parametrize("sql,src,dst,code", [
    # each output below was refused by the real engine, or is not in the target's documentation
    ("SELECT id, LEVEL AS l FROM emp START WITH boss IS NULL CONNECT BY PRIOR id = boss", "oracle", "postgres", "missing_construct"),
    ("SELECT ROWNUM AS r, a FROM t", "oracle", "postgres", "missing_construct"),
    ("SELECT first_name || ' ' + last_name FROM p", "tsql", "postgres", "missing_construct"),
    ("SELECT id FROM t WHERE REGEXP_I_LIKE(name, '^ab')", "postgres", "databricks", "missing_function"),
    ("SELECT id FROM t WHERE tags @> ARRAY('vip')", "postgres", "databricks", "invalid_syntax"),
    ("SELECT t.id FROM t, LATERAL EXPLODE(input => t.items) AS f(a, b)", "snowflake", "databricks", "missing_construct"),
    ('SELECT id FROM "d"."events_*" WHERE _TABLE_SUFFIX > \'2026\'', "bigquery", "snowflake", "missing_construct"),
    ("SELECT '1' + 1 AS a", "mysql", "bigquery", "missing_construct"),
    ("SELECT NOW() AS n", "mysql", "bigquery", "missing_function"),
    ("SELECT id, name, COUNT(*) AS c FROM t GROUP BY id", "mysql", "postgres", "group_by_missing"),
    ("SELECT d (FORMAT 'YYYY') AS s FROM t", "teradata", "snowflake", "invalid_syntax"),
    ("SELECT a FROM t WHERE d > DATE - 7", "teradata", "snowflake", "missing_construct"),
    ("SELECT ARRAY_AGG(x ORDER BY ts LIMIT 3) AS xs FROM t", "bigquery", "snowflake", "missing_construct"),
    ("SELECT a OR ' ' OR b AS s FROM t", "mysql", "postgres", "missing_construct"),
    ("SELECT DATE(d, '+7 days') AS s FROM t", "sqlite", "postgres", "missing_construct"),
])
def test_output_the_target_refuses_is_found(sql, src, dst, code):
    assert code in problems(sql, src, dst)


@pytest.mark.parametrize("sql,src,dst", [
    ("WITH a (x) AS (SELECT 1) SELECT x FROM a", "postgres", "mysql"),
    ("SELECT u.x FROM UNNEST(ARRAY[1, 2]) AS u(x)", "trino", "postgres"),
    ("SELECT CAST(a AS VARCHAR(8)), b::DECIMAL(10, 2) FROM t", "tsql", "postgres"),
    ("SELECT region, SUM(q) FROM t GROUP BY 1", "mysql", "postgres"),
    ("SELECT LOWER(name) AS n, COUNT(*) FROM t GROUP BY LOWER(name)", "mysql", "postgres"),
    ("SELECT a + '7 days'::INTERVAL FROM t", "postgres", "postgres"),
    ("SELECT '1' + 1", "mysql", "sqlite"),
])
def test_valid_output_is_left_alone(sql, src, dst):
    assert problems(sql, src, dst) == []


def test_a_users_own_function_is_a_warning_and_a_missing_builtin_an_error():
    it = one("CREATE VIEW v AS SELECT my_udf(x) AS a FROM t", "mysql", "postgres")
    assert {(f["code"], f["level"]) for f in it["findings"]} == {("passthrough_function", "warning")}
    it = one("CREATE VIEW v AS SELECT checksum(x) AS a FROM t", "trino", "spark")
    assert it["status"] == "error" and "unknown_function" in [f["code"] for f in it["findings"]]


def test_a_route_without_tested_rules_is_never_clean():
    r = json.loads(S.convert("CREATE VIEW v AS SELECT a FROM t; CREATE VIEW w AS SELECT b FROM t ORDER BY b",
                             json.dumps({"source": "mysql", "target": "bigquery"})))
    assert [it["status"] for it in r["items"]] == ["unverified", "unverified"]
    assert "not verified" in r["route_note"]["en"] and "não verificado" in r["route_note"]["pt"]
    assert "not verified" in S.report_markdown(r)
    ok = json.loads(S.convert("CREATE VIEW v AS SELECT a FROM t", json.dumps({"source": "trino", "target": "spark"})))
    assert ok["items"][0]["status"] == "clean" and ok["route_note"] is None


def test_a_project_file_on_an_untested_route_is_not_clean_either():
    r = json.loads(S.convert_project(json.dumps([{"path": "a.sql", "text": "CREATE VIEW v AS SELECT a FROM t"}]),
                                     json.dumps({"source": "mysql", "target": "bigquery"})))
    assert r["per_file"][0]["status"] == "unverified"


def test_every_fixture_route_is_covered_and_experimental_sources_are_not():
    for a, b in S.FIXTURES - {("cobol", "oracle")}:
        assert S.covered(a, b), (a, b)
    assert not S.covered("cobol", "oracle") and not S.covered("abap", "postgres") and not S.covered("oracle", "clickhouse")
    names = {tuple(n.rsplit(".", 1)[0].split("_to_")) for n in os.listdir(os.path.join(HERE, "fixtures"))}
    assert S.FIXTURES == names


def test_sqlite_prepares_the_statement_against_empty_tables():
    assert prepare.prepare("SELECT a, UPPER(b) AS u FROM s.t WHERE c > 1", "sqlite") == ("sqlite", "passed", "")
    engine, state, why = prepare.prepare("SELECT NO_SUCH(a) FROM t", "sqlite")
    assert state == "refused" and "NO_SUCH" in why


def test_an_engine_refusal_becomes_an_error(monkeypatch):
    monkeypatch.setattr(prepare, "prepare", lambda sql, dst: ("sqlite", "refused", "near X: syntax error"))
    it = one("CREATE VIEW v AS SELECT a FROM t", "postgres", "sqlite")
    assert it["status"] == "error" and it["findings"][-1]["code"] == "engine_refused"


ENGINES = sorted({"sqlite", *(["duckdb"] if prepare.available("duckdb") else []), *prepare._engines()})


@pytest.mark.parametrize("dst", ENGINES)
def test_the_browser_check_already_knows_what_the_engine_refuses(dst):
    """The page has no engines, so what a real one refuses must be caught by the rules above it."""
    missed, passed = [], 0
    for src in S.DIALECTS:
        for q in route_probes.probes(src) if src != dst else []:
            it = one(q, src, dst)
            passed += bool(it.get("prepared_on"))
            missed += [(src, q, f["en"]) for f in it["findings"] if f["code"] == "engine_refused"]
    assert not missed
    assert passed > 300


@pytest.mark.parametrize("engine", ["postgres", "mysql", "trino", "spark"])
def test_preparing_never_touches_a_table_that_is_already_there(engine):
    if prepare.available(engine) != engine:
        pytest.skip(f"SHIFTPROOF_CHECK has no {engine}")
    import verify
    conn = verify.connect(prepare._engines()[engine], write=True)

    def run(sql):
        cur = conn.cursor()
        cur.execute(sql)
        out = cur.fetchall() if engine == "trino" or sql.startswith("SELECT") else None
        cur.close()
        if engine in ("postgres", "mysql"):
            conn.commit()
        return out
    run("DROP TABLE IF EXISTS already_there")
    run("CREATE TABLE already_there (a INT)")
    run("INSERT INTO already_there VALUES (7)")
    assert prepare.prepare("SELECT a, b FROM already_there WHERE b LIKE 'x%'", engine)[1] == "passed"
    assert [tuple(r) for r in run("SELECT a FROM already_there")] == [(7,)]
    run("DROP TABLE already_there")

"""The review's defects on real engines: the original SQL runs on the old engine, the converted SQL on the new one,
and the rows have to be the same. Engines come from LIVE_ENGINES, as in test_live_engines.py; a pair whose engines
are not there is skipped. Snowflake, Databricks, BigQuery and Teradata have no free engine for CI: for those,
test_review_defects.py compares the text with their documentation.
"""
import datetime
import decimal
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import shiftproof as S  # noqa: E402
import verify as V  # noqa: E402

TYPES = {"oracle": ("NUMBER(10)", "VARCHAR2(30)", "DATE"), "tsql": ("INT", "VARCHAR(30)", "DATETIME2"), "mysql": ("INT", "VARCHAR(30)", "DATETIME"),
         "spark": ("INT", "STRING", "TIMESTAMP"), "duckdb": ("INT", "VARCHAR", "TIMESTAMP"), "sqlite": ("INT", "TEXT", "TEXT")}
ROWS = [(1, None, "Ana", 5, "2026-01-31 23:59:00"), (2, 1, "bob", 7, "2026-02-01 00:01:00"), (3, 1, "Abel", 7, "2025-12-31 12:00:00"),
        (4, 2, "abe", None, "2024-02-29 06:30:00"), (5, 4, "Zed", 9, "2026-03-10 00:00:00")]

CASES = [
    ("tsql", "SELECT id, name + ' ' + name + '!' AS n FROM rl_emp", "postgres mysql trino spark duckdb sqlite oracle"),
    ("tsql", "SELECT id, DATEDIFF(day, hire_date, '2026-02-01') AS n FROM rl_emp", "postgres mysql trino duckdb"),
    ("tsql", "SELECT id, DATEDIFF(day, hire_date, hire_date) AS n FROM rl_emp", "postgres mysql trino spark duckdb oracle"),
    ("tsql", "SELECT id, CONVERT(varchar(8), hire_date, 112) AS s, CONVERT(varchar(10), hire_date, 103) AS t, CONVERT(varchar(8), hire_date, 12) AS u FROM rl_emp",
     "postgres mysql trino spark duckdb"),
    ("oracle", "SELECT id, LEVEL AS lvl FROM rl_emp WHERE id <> 2 START WITH boss IS NULL CONNECT BY PRIOR id = boss ORDER BY id", "postgres mysql duckdb sqlite"),
    ("oracle", "SELECT id, LEVEL AS lvl FROM rl_emp e START WITH e.name = 'bob' CONNECT BY PRIOR e.id = e.boss AND LEVEL <= 2", "postgres mysql duckdb sqlite"),
    ("oracle", "SELECT LEVEL AS n FROM dual CONNECT BY LEVEL <= 5", "postgres mysql duckdb sqlite"),
    ("oracle", "SELECT id FROM (SELECT id FROM rl_emp ORDER BY hire_date) WHERE ROWNUM <= 2", "postgres mysql trino spark duckdb sqlite"),
    ("oracle", "SELECT id FROM rl_emp WHERE id > 4 AND ROWNUM <= 2", "postgres mysql trino spark duckdb sqlite"),
    ("oracle", "SELECT id, ROUND(TO_DATE('2026-03-01 12:00', 'YYYY-MM-DD HH24:MI') - hire_date, 4) AS d FROM rl_emp", "postgres mysql trino spark duckdb"),
    ("oracle", "SELECT id FROM rl_emp WHERE hire_date > TO_DATE('2026-02-01', 'YYYY-MM-DD') - 1/24", "postgres mysql trino spark duckdb"),
    ("oracle", "SELECT id, TO_CHAR(hire_date, 'YYYY-MM-DD HH24:MI:SS') AS s, TO_CHAR(hire_date + 30, 'DD/MM/YYYY') AS t FROM rl_emp", "postgres mysql trino spark duckdb"),
    ("postgres", "SELECT id FROM rl_emp WHERE name ~* '^ab'", "mysql trino spark duckdb"),
    ("postgres", "SELECT id FROM rl_emp WHERE name !~* 'b'", "mysql trino spark duckdb"),
    ("postgres", "SELECT id FROM rl_emp WHERE ARRAY[id, boss] @> ARRAY[1]", "trino spark duckdb"),
    ("postgres", "SELECT id FROM rl_emp WHERE ARRAY[id, qty] <@ ARRAY[1, 2, 5, 7]", "trino spark duckdb"),
    ("postgres", "SELECT id FROM rl_emp WHERE ARRAY[id, 2] && ARRAY[5, 2]", "trino spark duckdb"),
    ("postgres", "SELECT DISTINCT ON (qty) qty, name FROM rl_emp ORDER BY qty DESC, id DESC LIMIT 3", "mysql trino spark duckdb sqlite"),
    ("postgres", "SELECT DISTINCT ON (qty) name FROM rl_emp ORDER BY qty, hire_date", "mysql trino spark duckdb sqlite"),
    ("mysql", "SELECT id, '1' + id AS a, '1.5' * 2 AS b FROM rl_emp", "postgres trino spark duckdb"),
    ("mysql", "SELECT id, name, COUNT(*) AS c FROM rl_emp GROUP BY id, name", "postgres trino spark duckdb"),
    ("mysql", "SELECT id, DATEDIFF('2026-02-01', hire_date) AS n FROM rl_emp", "postgres trino spark duckdb"),
    ("duckdb", "SELECT id, qty FROM rl_emp QUALIFY ROW_NUMBER() OVER (PARTITION BY qty ORDER BY id) = 1 ORDER BY hire_date DESC LIMIT 2", "postgres mysql trino spark sqlite"),
]


def plain(v):
    if isinstance(v, (bool, int, float, decimal.Decimal)):
        return round(float(v), 3)
    if isinstance(v, datetime.datetime):
        return v.isoformat(" ")
    return v


def rows(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return [tuple(plain(v) for v in r) for r in cur.fetchall()]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    urls = dict(p.split("=", 1) for p in os.environ.get("LIVE_ENGINES", "").split())
    if not urls:
        pytest.skip("set LIVE_ENGINES to run the review's cases on real engines")
    tmp, conns = tmp_path_factory.mktemp("review"), {}
    urls.setdefault("duckdb", f"duckdb:///{tmp}/r.duckdb")
    urls.setdefault("sqlite", f"sqlite:///{tmp}/r.db")
    for name, url in urls.items():
        conn = V.connect(url, write=True)
        num, text, ts = TYPES.get(name, ("INT", "VARCHAR(30)", "TIMESTAMP"))

        def run(sql):
            cur = conn.cursor()
            cur.execute(sql)
            if name == "trino":
                cur.fetchall()
        try:
            run("DROP TABLE rl_emp")
        except Exception:
            if name != "trino":
                conn.rollback() if hasattr(conn, "rollback") and name in ("postgres", "oracle", "tsql") else None
        run(f"CREATE TABLE rl_emp (id {num}, boss {num}, name {text}, qty {num}, hire_date {ts})")
        for r in ROWS:
            when = f"'{r[4]}'" if name in ("mysql", "sqlite", "tsql") else f"TIMESTAMP '{r[4]}'"
            run("INSERT INTO rl_emp VALUES (" + ", ".join("NULL" if v is None else f"'{v}'" if isinstance(v, str) else str(v) for v in r[:4]) + f", {when})")
        if name in ("postgres", "mysql", "tsql", "oracle", "sqlite"):
            conn.commit()
        conns[name] = conn
    return conns


@pytest.mark.parametrize("src,sql,dst", [(s, q, d) for s, q, ds in CASES for d in ds.split()])
def test_same_rows_on_both_engines(live, src, sql, dst):
    if src not in live or dst not in live:
        pytest.skip(f"needs {src} and {dst}")
    it = json.loads(S.convert(sql, json.dumps({"source": src, "target": dst, "output": "sql"})))["items"][0]
    assert it["status"] != "error", [f["en"] for f in it["findings"] if f["level"] == "error"]
    want, got = rows(live[src], sql), rows(live[dst], it["target_sql"].rstrip(";"))
    if "ORDER BY" not in sql.split("OVER (")[0].split("(SELECT")[0] and "LIMIT" not in sql:
        want, got = sorted(want, key=str), sorted(got, key=str)
    assert got == want, it["target_sql"]

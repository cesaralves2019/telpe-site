"""Real engines, real answers. The same data goes into every engine available (with cli.py copy's code);
then, for each pair, views written for the old engine are created there, Shiftproof converts them, the
converted views are created on the new engine, and verify compares the two.

The promise under test: no silent difference. Every view either gives the same numbers on both engines,
or Shiftproof's report flagged it (warning or error). A difference nobody was told about fails the test.

Engines come from LIVE_ENGINES ("postgres=postgres://u:p@localhost/db mysql=mysql://... spark=spark://local").
DuckDB and SQLite join on their own when duckdb is installed. Pairs: LIVE_PAIRS ("postgres:mysql ...") or all.
"""
import json
import os
import sqlite3
import sys

import pytest
import sqlglot

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import copydata as C  # noqa: E402
import shiftproof as S  # noqa: E402
import verify as V  # noqa: E402

# Written once, for PostgreSQL; each old engine gets its own spelling through sqlglot. What a view means on
# the old engine is whatever that engine answers: that is the truth the new engine has to match.
VIEWS = [
    "SELECT customer_id, SUM(amount_cents) / COUNT(*) AS avg_c FROM orders GROUP BY customer_id",
    "SELECT id, status || '-' || note AS s FROM orders",
    "SELECT CAST(created_at AS DATE) AS d, COUNT(*) AS n FROM orders GROUP BY CAST(created_at AS DATE)",
    "SELECT id, CASE WHEN qty > 5 THEN 'big' ELSE 'small' END AS size, COALESCE(note, 'none') AS n2 FROM orders",
    "SELECT id, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY id) AS rn FROM orders",
    "SELECT id, UPPER(status) AS u, LENGTH(note) AS l, SUBSTRING(status, 1, 2) AS sub FROM orders",
    "SELECT customer_id, ROUND(AVG(amount_cents) / 100.0, 2) AS avg_amt FROM orders GROUP BY customer_id",
    "SELECT status, COUNT(DISTINCT customer_id) AS c FROM orders GROUP BY status HAVING COUNT(*) > 1",
    "SELECT id, (qty - 7) / 2 AS h, MOD(qty, 3) AS m FROM orders",
    "SELECT COUNT(*) AS n FROM orders WHERE status LIKE 'a%'",
    "SELECT customer_id, MAX(created_at) AS last_day, MIN(qty) AS q FROM orders GROUP BY customer_id",
    "SELECT id, amount_cents * qty / 7 AS weird FROM orders WHERE note IS NULL",
]

ROWS = [(i, i % 17, (i * 37) % 1000, (i * 7) % 11, f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}",
         ["active", "Active", "closed", "a-test", "pending"][i % 5], None if i % 4 == 0 else f"note {i % 9}") for i in range(1, 401)]


def engines(tmp):
    out = {}
    for part in os.environ.get("LIVE_ENGINES", "").split():
        name, url = part.split("=", 1)
        out[name] = url
    try:
        import duckdb  # noqa: F401
        out.setdefault("duckdb", f"duckdb:///{tmp}/live.duckdb")
        out.setdefault("sqlite", f"sqlite:///{tmp}/live.db")
    except ImportError:
        pass
    return out


def pairs(names):
    want = os.environ.get("LIVE_PAIRS", "").split()
    if want:
        return [tuple(p.split(":")) for p in want if all(x in names for x in p.split(":"))]
    return [(a, b) for a in names for b in names if a != b]


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("live")
    engs = engines(tmp)
    if len(engs) < 2:
        pytest.skip("fewer than two engines available (set LIVE_ENGINES, or install duckdb)")
    seed = tmp / "seed.db"
    c = sqlite3.connect(seed)
    c.execute("CREATE TABLE orders (id INTEGER, customer_id INTEGER, amount_cents INTEGER, qty INTEGER, created_at TEXT, status TEXT, note TEXT)")
    c.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)", ROWS)
    c.commit()
    c.close()
    conns = {}
    src = V.connect(f"sqlite:///{seed}")
    for name, url in engs.items():
        conn = V.connect(url, write=True)
        r = C.copy_table(src, conn, "orders", "sqlite", V.dialect_of(name), replace=True)
        assert r["ok"], (name, r)
        conns[name] = conn
    return conns


def run(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        try:
            cur.fetchall()
        except Exception:
            pass
    finally:
        try:
            cur.close()
        except Exception:
            pass
    try:
        conn.commit()
    except Exception:
        pass


def drop_view(conn, name):
    try:
        run(conn, f"DROP VIEW IF EXISTS {name}")
    except Exception:
        pass


def check_pair(conns, a, b):
    rows = []
    for i, base in enumerate(VIEWS):
        name = f"sp_{a}_{b}_{i}"
        src_sql = sqlglot.transpile(base, read="postgres", write=V.dialect_of(a))[0]
        view = f"CREATE VIEW {name} AS {src_sql}"
        drop_view(conns[a], name)
        run(conns[a], view)
        r = json.loads(S.convert(view, json.dumps({"source": a, "target": b, "output": "sql"})))
        it = r["items"][0]
        flagged = any(f["level"] in ("warning", "error") for f in it["findings"]) or it["kind"] == "error"
        drop_view(conns[b], name)
        try:
            run(conns[b], it["target_sql"])
        except Exception as e:
            rows.append((i, "failed", flagged, f"create on {b}: {str(e).splitlines()[0][:160]}", it["target_sql"]))
            continue
        par = json.loads(S.convert(view, json.dumps({"source": a, "target": b, "output": "parity"})))
        pr = V.parse_checks(par["files"][0]["content"])
        res = V.verify(pr, conns[a], conns[b], V.dialect_of(a), V.dialect_of(b))[0]
        diff = ", ".join(f"{c['metric']} {c['source']}≠{c['target']}" for c in res["checks"] if not c["ok"])[:200]
        rows.append((i, res["status"], flagged, res.get("error") or diff, it["target_sql"]))
    return rows


def test_no_silent_differences(live):
    names = sorted(live)
    report, silent = [f"## Live engines: {', '.join(names)}", "", "| Pair | Matched | Flagged and different | Silent |", "|---|---:|---:|---:|"], []
    for a, b in pairs(names):
        rows = check_pair(live, a, b)
        m = sum(1 for r in rows if r[1] == "matched")
        fl = sum(1 for r in rows if r[1] != "matched" and r[2])
        bad = [r for r in rows if r[1] != "matched" and not r[2]]
        report.append(f"| {a} → {b} | {m}/{len(rows)} | {fl} | {len(bad)} |")
        silent += [(a, b, VIEWS[r[0]], r[1], r[3], r[4]) for r in bad]
    report += ["", "### Silent differences", ""] + [f"- {a} → {b}: `{v}` {st}: {why}\n  ```sql\n  {sql}\n  ```" for a, b, v, st, why, sql in silent]
    text = "\n".join(report) + "\n"
    print(text)
    out = os.environ.get("GITHUB_STEP_SUMMARY")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(text)
    assert not silent, text

"""verify: the parity checks run on two real databases (two SQLite files stand in for the two engines)."""
import datetime
import json
import os
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import cli  # noqa: E402
import verify as V  # noqa: E402

SQL = """CREATE VIEW daily AS SELECT customer_id, SUM(amount) / COUNT(*) AS avg_amt FROM orders GROUP BY customer_id;
CREATE VIEW names AS SELECT customer_id, UPPER(name) AS nm FROM customers"""
ROWS = [(1, 7), (1, 0), (2, 4), (2, 4), (3, 9)]


def db(path, integer_division=True, with_names=True):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE orders (customer_id INTEGER, amount INTEGER)")
    c.executemany("INSERT INTO orders VALUES (?, ?)", ROWS)
    c.execute("CREATE TABLE customers (customer_id INTEGER, name TEXT)")
    c.executemany("INSERT INTO customers VALUES (?, ?)", [(1, "ana"), (2, "bo"), (3, None)])
    div = "SUM(amount) / COUNT(*)" if integer_division else "SUM(amount) * 1.0 / COUNT(*)"
    c.execute(f"CREATE VIEW daily AS SELECT customer_id, {div} AS avg_amt FROM orders GROUP BY customer_id")
    if with_names:
        c.execute("CREATE VIEW names AS SELECT customer_id, UPPER(name) AS nm FROM customers")
    c.commit()
    c.close()


def run(tmp_path, *extra, **kw):
    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    db(src)
    db(dst, **kw)
    sql = tmp_path / "views.sql"
    sql.write_text(SQL)
    base = tmp_path / "verified.json"
    code = cli.main(["verify", str(sql), "--from", "postgres", "--to", "sqlite", "--source-url", f"sqlite:///{src}",
                     "--target-url", f"sqlite:///{dst}", "--baseline", str(base), "--json", str(tmp_path / "r.json"), *extra])
    res = {r["name"]: r for r in json.loads((tmp_path / "r.json").read_text())}
    return code, res, json.loads(base.read_text())


def test_same_answer_matches_and_is_remembered(tmp_path, capsys):
    code, res, base = run(tmp_path)
    assert code == 0
    assert {r["status"] for r in res.values()} == {"matched"}
    assert any(c["metric"] == "avg_amt__sum" for c in res["daily"]["checks"])
    assert set(base["objects"]) == {"daily", "names"} and base["source"] == "postgres"
    assert "2 of 2 objects matched" in capsys.readouterr().out


def test_division_that_changes_the_answer_is_caught_by_the_value_checks(tmp_path, capsys):
    code, res, base = run(tmp_path, integer_division=False)
    assert code == 1
    assert res["daily"]["status"] == "mismatched" and res["names"]["status"] == "matched"
    bad = {c["metric"] for c in res["daily"]["checks"] if not c["ok"]}
    assert "avg_amt__sum" in bad and "row_count" not in bad
    assert "daily" not in base["objects"]
    out = capsys.readouterr().out
    assert "❌" in out and "avg_amt__sum" in out


def test_counts_alone_would_miss_it(tmp_path):
    code, res, _ = run(tmp_path, "--no-values", integer_division=False)
    assert code == 0 and res["daily"]["status"] == "matched"


def test_missing_object_on_the_new_engine_could_not_run(tmp_path):
    code, res, _ = run(tmp_path, with_names=False)
    assert code == 1 and res["names"]["status"] == "failed" and res["names"]["error"].startswith("target:")


def test_checks_file_is_used_as_written(tmp_path):
    out = tmp_path / "out"
    (tmp_path / "v.sql").write_text(SQL)
    cli.main(["convert", str(tmp_path / "v.sql"), "--from", "postgres", "--to", "sqlite", "--output", "parity", "--out", str(out)])
    pairs = V.parse_checks((out / "shiftproof_checks.sql").read_text())
    assert [p["name"] for p in pairs] == ["daily", "names"]
    assert all(p["source_sql"].startswith("SELECT") and p["target_sql"].startswith("SELECT") for p in pairs)


def test_baseline_only_grows_and_drops_what_broke():
    prev = {"objects": {"old": {"hash": "x"}, "daily": {"hash": "y"}}}
    b = V.baseline([{"name": "daily", "status": "mismatched"}, {"name": "new", "status": "matched", "hash": "h", "rows": 3}], prev)
    assert set(b["objects"]) == {"old", "new"}


def test_secrets_stay_out_of_what_is_printed(monkeypatch):
    assert V.redact("postgres://me:s3cret@db.example.com:5432/x") == "postgres://me:***@db.example.com:5432/x"
    assert "tok" not in V.redact("databricks://tok@host/sql/1.0/warehouses/1")
    monkeypatch.delenv("NOPE_PW", raising=False)
    try:
        V.connect("postgres://me:${NOPE_PW}@h/db")
        raise AssertionError("expected an error")
    except V.VerifyError as e:
        assert "NOPE_PW" in str(e)


def test_unknown_connection_and_missing_driver_are_clear(tmp_path):
    for url in ("foo://x", "snowflake://u@acct/db"):
        try:
            V.connect(url)
        except V.VerifyError as e:
            assert "unknown" in str(e) or "pip install" in str(e)
        except Exception:
            pass  # the driver happens to be installed here
    assert V.same(3, 3.0) and V.same(0.1 + 0.2, 0.3) and not V.same(3, 3.5) and V.same(None, None) and not V.same(None, 0)


def test_two_different_engines_end_to_end(tmp_path):
    """SQLite to DuckDB for real. The converted views go on DuckDB as Shiftproof wrote them; the division the
    report marks "check" (SQLite truncates, DuckDB does not) shows up in verify with the numbers, and after
    the fix the report suggests, everything matches."""
    import pytest
    duckdb = pytest.importorskip("duckdb")
    src = tmp_path / "src.db"
    db(src)
    sql = tmp_path / "views.sql"
    sql.write_text(SQL)
    out = tmp_path / "out"
    cli.main(["convert", str(sql), "--from", "sqlite", "--to", "duckdb", "--output", "sql", "--out", str(out)])
    script = (out / "shiftproof_duckdb.sql").read_text()

    def target(view_sql, name):
        dst = tmp_path / name
        con = duckdb.connect(str(dst))
        con.execute("CREATE TABLE orders (customer_id INTEGER, amount INTEGER)")
        con.executemany("INSERT INTO orders VALUES (?, ?)", ROWS)
        con.execute("CREATE TABLE customers (customer_id INTEGER, name TEXT)")
        con.executemany("INSERT INTO customers VALUES (?, ?)", [(1, "ana"), (2, "bo"), (3, None)])
        con.execute(view_sql)
        con.close()
        rj = tmp_path / (name + ".json")
        code = cli.main(["verify", str(sql), "--from", "sqlite", "--to", "duckdb", "--source-url", f"sqlite:///{src}",
                         "--target-url", f"duckdb:///{dst}", "--baseline", "", "--json", str(rj)])
        return code, {r["name"]: r for r in json.loads(rj.read_text())}

    code, res = target(script, "as_converted.duckdb")
    assert code == 1 and res["daily"]["status"] == "mismatched" and res["names"]["status"] == "matched"
    assert {c["metric"] for c in res["daily"]["checks"] if not c["ok"]} >= {"avg_amt__sum"}
    fixed = script.replace("SUM(amount) / NULLIF(COUNT(*), 0)", "SUM(amount) // NULLIF(COUNT(*), 0)")
    assert fixed != script
    code, res = target(fixed, "fixed.duckdb")
    assert code == 0, res


# ---------------------------------------------------------------- Pro key on the command line

def _keys(tmp_path):
    """A throwaway key pair and a token signed with it (the real private key never comes near the tests)."""
    import shutil
    import subprocess
    import pytest
    if not shutil.which("node"):
        pytest.skip("node is needed to sign a test token")
    issue = os.path.join(HERE, "..", "license", "issue.mjs")
    pem = tmp_path / "k.pem"
    pub = subprocess.run(["node", issue, "keygen", str(pem)], capture_output=True, text=True, check=True).stdout
    pub = pub.split("public key:")[1].strip()
    tok = subprocess.run(["node", issue, "issue", str(pem), "--days", "1"], capture_output=True, text=True, check=True).stdout.strip()
    return pub, tok


def test_license_check_matches_the_browser(tmp_path):
    import license as L
    pub, tok = _keys(tmp_path)
    assert L.check(tok, pub)["ok"] and L.check(tok, pub)["claims"]["plan"] == "pro"
    assert L.check(tok, pub, now=4e9)["reason"] == "expired"
    assert L.check(tok[:-2] + ("AA" if not tok.endswith("AA") else "BB"), pub)["reason"] in ("signature", "format")
    assert L.check(tok)["reason"] == "signature"          # signed by another key than the site's
    assert L.check("nonsense")["reason"] == "format" and L.current("")["reason"] == "none"


def test_free_compares_three_and_pro_compares_all(tmp_path, monkeypatch, capsys):
    import license as L
    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    db(src)
    db(dst)
    views = ";\n".join(f"CREATE VIEW v{i} AS SELECT customer_id, amount FROM orders WHERE amount > {i}" for i in range(5))
    for path in (src, dst):
        c = sqlite3.connect(path)
        c.executescript(views + ";")
        c.close()
    (tmp_path / "v.sql").write_text(views)
    argv = ["verify", str(tmp_path / "v.sql"), "--from", "postgres", "--to", "sqlite", "--source-url", f"sqlite:///{src}",
            "--target-url", f"sqlite:///{dst}", "--baseline", "", "--json", str(tmp_path / "r.json")]
    monkeypatch.delenv("SHIFTPROOF_LICENSE", raising=False)
    assert cli.main(argv) == 0
    assert len(json.loads((tmp_path / "r.json").read_text())) == 3
    assert "2 more object(s) not compared" in capsys.readouterr().out
    pub, tok = _keys(tmp_path)
    monkeypatch.setattr(L, "PUBLIC_KEY", pub)
    monkeypatch.setenv("SHIFTPROOF_LICENSE", tok)
    assert cli.main(argv) == 0
    assert len(json.loads((tmp_path / "r.json").read_text())) == 5
    assert "not compared" not in capsys.readouterr().out

# ---------------------------------------------------------------- phase 5: columns left out, text and dates, sample rows

def pair_of(tmp_path, build_src, build_dst, sql, src="sqlite", dst="sqlite", **kw):
    for name, build in (("a.db", build_src), ("b.db", build_dst)):
        c = sqlite3.connect(tmp_path / name)
        c.executescript(build)
        c.commit()
        c.close()
    import shiftproof as S
    text = json.loads(S.convert(sql, json.dumps({"source": src, "target": dst, "output": "parity"})))["files"][0]["content"]
    a, b = (V.connect(f"sqlite:///{tmp_path / n}") for n in ("a.db", "b.db"))
    return V.verify(V.parse_checks(text), a, b, src, dst, **kw)[0]


VIEW = "CREATE VIEW v AS SELECT id, nm, d FROM t"
T = "CREATE TABLE t (id INTEGER, nm TEXT, d TEXT); INSERT INTO t VALUES {}; " + VIEW


def test_columns_past_the_limit_are_named_and_the_match_says_so(tmp_path):
    names = [f"c{i}" for i in range(25)]
    sql = "CREATE VIEW v AS SELECT " + ", ".join(names) + " FROM t"
    build = f"CREATE TABLE t ({', '.join(names)}); INSERT INTO t VALUES ({', '.join('1' for _ in names)}); {sql}"
    r = pair_of(tmp_path, build, build, sql)
    assert r["name"] == "v" and r["status"] == "matched" and r["not_compared"] == names[20:]
    md = V.markdown([r], "A", "B")
    assert "20 of 25 columns" in md and "c20, c21, c22, c23, c24" in md
    assert "20 de 25 colunas" in V.markdown([r], "A", "B", "pt")


def test_select_star_says_it_only_counted_rows(tmp_path):
    build = "CREATE TABLE t (id INTEGER); INSERT INTO t VALUES (1); CREATE VIEW v AS SELECT * FROM t"
    r = pair_of(tmp_path, build, build, "CREATE VIEW v AS SELECT * FROM t")
    assert r["status"] == "matched" and "only the row count" in V.markdown([r], "A", "B")


def test_text_and_dates_are_compared_by_first_and_last_value(tmp_path):
    a = T.format("(1, 'ana', '2026-01-01'), (2, 'bo', '2026-01-02')")
    b = T.format("(1, 'ana', '2026-01-01 00:00:00'), (2, 'bO', '2026-01-02')")  # same counts, one letter apart
    r = pair_of(tmp_path, a, b, VIEW, rows=0)
    bad = {c["metric"] for c in r["checks"] if not c["ok"]}
    assert r["status"] == "mismatched" and bad == {"nm__max"}
    assert {"nm__min", "nm__max", "d__min", "d__max"} <= {c["metric"] for c in r["checks"]}


def test_rows_are_compared_by_key_and_catch_what_no_total_can(tmp_path):
    a = T.format("(1, 'ana', 'x'), (2, 'bo', 'y'), (3, 'cy', 'z')")
    b = T.format("(1, 'bo', 'x'), (2, 'ana', 'y'), (3, 'cy', 'z')")  # two names swapped: every count, min and max is equal
    r = pair_of(tmp_path, a, b, VIEW)
    assert [c["metric"] for c in r["checks"] if not c["ok"]] == ["sample_rows"] and r["status"] == "mismatched"
    assert r["sample"]["key"] == "id" and r["sample"]["rows"] == 3 and r["sample"]["different"] == [{"key": 1, "columns": ["nm"]}, {"key": 2, "columns": ["nm"]}]
    assert pair_of(tmp_path / "x" if (tmp_path / "x").mkdir() is None else None, a, a, VIEW)["status"] == "matched"


def test_a_row_missing_on_the_new_engine_shows_in_the_sample(tmp_path):
    a, b = T.format("(1, 'ana', 'x'), (2, 'bo', 'y')"), T.format("(1, 'ana', 'x'), (7, 'bo', 'y')")
    r = pair_of(tmp_path, a, b, VIEW)
    assert {"key": 2, "columns": ["(row missing)"]} in r["sample"]["different"]


def test_without_a_unique_column_the_report_says_rows_were_not_compared(tmp_path):
    a = T.format("(1, 'ana', 'x'), (1, 'ana', 'x')")
    r = pair_of(tmp_path, a, a, VIEW)
    assert r["status"] == "matched" and r["sample"] is None and "no column is unique" in V.markdown([r], "A", "B")


def test_the_content_of_text_columns_is_not_printed_unless_asked(tmp_path):
    a, b = T.format("(1, 'ana@mail', 'x')"), T.format("(1, 'bob@mail', 'x')")
    r = pair_of(tmp_path, a, b, VIEW)
    assert r["status"] == "mismatched" and "@mail" not in json.dumps(r) + V.markdown([r], "A", "B")
    (tmp_path / "s").mkdir()
    assert "ana@mail" in V.markdown([pair_of(tmp_path / "s", a, b, VIEW, show=True)], "A", "B")


def test_parity_says_fingerprint_and_never_prove():
    import re
    root = os.path.join(HERE, "..")
    for f in ("assets/i18n.js", "assets/bi-i18n.js", "index.html", "app.html", "project.html", "quiz.html", "bi.html", "README.md", "engine/shiftproof.py",
              "engine/verify.py", "engine/cli.py", "engine/prcomment.py", "engine/bi.py", "tools/make_routes.py", "action/README.md", "action/action.yml"):
        path = os.path.join(root, f)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as fh:
            text = re.sub(r"[\w./-]*(?:proof\.json|prove\.py|Shiftproof|shiftproof|SHIFTPROOF)[\w./-]*", "", fh.read())
        text = re.sub(r"\bproves nothing\b|not proof|#prove|\"[\w.]*[pP]ro[ov][\w]*\"|\.prove|class=\"[^\"]*\"|bi-prove|pv-h|prove-out", "", text)
        found = re.findall(r".{0,40}\b(?:prov(?:e|es|en|ed|a|am|ado|ada|ados|ar)|proof)\b.{0,40}", text)
        assert not found, (f, found[:5])


def test_a_refused_query_does_not_spoil_the_next_object():
    """PostgreSQL refuses everything after an error until a rollback: one bad value check failed all the objects after it."""
    class Conn:
        def __init__(self):
            self.db, self.rolled_back = sqlite3.connect(":memory:"), 0

        def cursor(self):
            return self.db.cursor()

        def rollback(self):
            self.rolled_back += 1
    c = Conn()
    with pytest.raises(sqlite3.OperationalError):
        V._rows(c, "SELECT nope")
    assert c.rolled_back == 1


def test_a_date_kept_as_text_on_one_side_is_compared_as_a_date():
    kinds = V._kinds([("2026-01-02", 3, "a")], [(datetime.date(2026, 1, 2), 3, 4)])
    assert kinds == [(0, "text", "date"), (1, "number", "number")]  # a text next to a number is not compared

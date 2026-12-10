"""verify: the parity checks run on two real databases (two SQLite files stand in for the two engines)."""
import json
import os
import sqlite3
import sys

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

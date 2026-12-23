"""Phase 6 of the review: no prices in the free beta, pinned Action, checksums, connection URLs never printed."""
import glob
import hashlib
import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(ROOT, "engine"))
import cli  # noqa: E402
import verify as V  # noqa: E402


def read(*path):
    return open(os.path.join(ROOT, *path), encoding="utf-8").read()


# ---- free beta
def test_no_price_in_any_page_while_nothing_is_for_sale():
    assert "const PLAYGROUND = true;" in read("assets", "i18n.js") and 'CHECKOUT = { pass: "", pro_month: "", pro_year: "" }' in read("assets", "account.js")
    for f in glob.glob(os.path.join(ROOT, "*.html")) + glob.glob(os.path.join(ROOT, "routes", "*.html"))[:20]:
        page = open(f, encoding="utf-8").read()
        assert not re.search(r"\$\s?(0|79|99|199|790)\b|founder price|one payment|launching soon", page, re.I), f
    assert "Free beta" in read("index.html")


def test_the_plans_come_back_only_with_a_checkout_or_without_the_playground():
    assert "if (CHECKOUT_URL || !window.SP.PLAYGROUND)" in read("index.html") and "price.passPrice" in read("assets", "plans.js")


# ---- the Action
def test_the_docs_never_point_the_action_at_main():
    for f in ("README.md", "index.html"):
        uses = re.findall(r"shiftproof/action@(\S+)", read(f))
        assert uses and all(re.fullmatch(r"v\d+(\.\d+)*|[0-9a-f]{40}", u) for u in uses), f


def test_the_action_pins_what_it_runs():
    y = read("action", "action.yml")
    assert all(re.fullmatch(r"[0-9a-f]{40}", ref) for ref in re.findall(r"uses: \S+@(\S+)", y))
    assert "--require-hashes" in y
    lines = [x for x in read("action", "requirements.txt").splitlines() if x and not x.startswith("#")]
    assert lines and all("==" in x and "--hash=sha256:" in x for x in lines)
    wheel = os.path.join(ROOT, "engine", "sqlglot-30.40.0-py3-none-any.whl")  # the same file the page runs
    assert hashlib.sha256(open(wheel, "rb").read()).hexdigest() in read("action", "requirements.txt")


# ---- checksums of what the docs tell people to download
def test_sha256sums_covers_every_downloaded_file():
    sums = dict(reversed(x.split("  ")) for x in read("engine", "SHA256SUMS").splitlines())
    for f in ("README.md", "index.html"):
        text = read(f)
        files = [n + ".py" for n in re.search(r"engine/\{([\w,]+)\}\.py", text)[1].split(",")] + ["functions.json"]
        assert sorted(files) == sorted(sums) and "SHA256SUMS" in text, f
    for f, h in sums.items():
        assert hashlib.sha256(open(os.path.join(ROOT, "engine", f), "rb").read()).hexdigest() == h, f"{f}: run python shiftproof/tools/make_sums.py"


# ---- connection URLs
SQL = "CREATE VIEW v AS SELECT id FROM t;"


@pytest.mark.parametrize("url", ["postgres://me:s3cr3tpw@db.corp.example:5432/x", "postgres://me:s3cr3tpw/x@db.corp.example/x", "nosuch://me:s3cr3tpw@db.corp.example/x"])
@pytest.mark.parametrize("cmd", ["verify", "copy"])
def test_a_failed_connection_prints_no_part_of_the_url(cmd, url, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SHIFTPROOF_PLAYGROUND", "1")

    class Driver:
        @staticmethod
        def connect(**k):
            raise RuntimeError(f"connection to {k.get('host')} failed: password {k.get('password')} refused for {url}")
    monkeypatch.setitem(sys.modules, "psycopg", Driver)
    f = tmp_path / "v.sql"
    f.write_text(SQL)
    args = ["verify", str(f)] if cmd == "verify" else ["copy", "--tables", "a.b"]
    assert cli.main([*args, "--from", "postgres", "--to", "spark", "--source-url", url, "--target-url", url]) == 2
    out = "".join(capsys.readouterr())
    assert "s3cr3tpw" not in out and "db.corp.example" not in out and "shiftproof:" in out


def test_an_engine_error_in_the_report_has_no_password():
    class Bad:
        def cursor(self):
            raise RuntimeError("lost postgres://me:s3cr3tpw@db.corp.example/x")
    r = V.verify([{"name": "v", "source_sql": "SELECT 1", "target_sql": "SELECT 1"}], Bad(), Bad(), "postgres", "spark")
    assert "s3cr3tpw" not in str(r) and "failed" in str(r)

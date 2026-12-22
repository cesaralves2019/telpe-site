"""Every route carries its level (verified, beta, experimental), and the site says the same thing the engine does."""
import glob
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SITE = os.path.dirname(ROOT)
sys.path[:0] = [os.path.join(ROOT, "engine"), os.path.join(ROOT, "tools"), HERE]
import prepare  # noqa: E402
import shiftproof as S  # noqa: E402

SOURCES = [*S.DIALECTS, *S.LEGACY, *S.SAP, S.PYSPARK]
TARGETS = [*S.DIALECTS, *S.TARGETS_EXTRA]


def read(*p):
    with open(os.path.join(ROOT, *p), encoding="utf-8") as fh:
        return fh.read()


def js(code):
    if not shutil.which("node"):
        pytest.skip("needs node")
    r = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# ---- the level itself

def test_verified_means_a_fixture_and_both_engines_live_in_ci():
    from test_live_engines import pairs
    from test_review_live import CASES
    live = set(pairs(sorted(S.LIVE))) | {(src, d) for src, _, dst in CASES for d in dst.split()}
    ci = open(os.path.join(SITE, ".github", "workflows", "shiftproof-live.yml"), encoding="utf-8").read()
    verified = [(a, b) for a in SOURCES for b in TARGETS if S.level(a, b) == "verified"]
    assert ("trino", "spark") in verified and ("oracle", "postgres") in verified
    for a, b in verified:
        assert (a, b) in S.FIXTURES and (a, b) in live, (a, b)
        for x in (a, b):
            assert x in ("duckdb", "sqlite") or f"{x}=" in ci, x


def test_beta_has_tested_rules_and_the_rest_is_experimental():
    for a in SOURCES:
        for b in TARGETS:
            assert (S.level(a, b) == "experimental") == (not S.covered(a, b)), (a, b)
    assert S.level("athena", "databricks") == S.level("snowflake", "databricks") == "beta"
    for a, b in (("cobol", "oracle"), ("abap", "snowflake"), ("oracle", "abap"), ("oracle", "clickhouse")):
        assert S.level(a, b) == "experimental"


def test_the_result_carries_the_level():
    r = json.loads(S.convert("SELECT a FROM t", json.dumps({"source": "trino", "target": "spark"})))
    assert r["level"] == "verified"
    p = json.loads(S.convert_project(json.dumps([{"path": "a.sql", "text": "SELECT a FROM t"}]), json.dumps({"source": "mysql", "target": "bigquery"})))
    assert p["level"] == "experimental"


def test_nothing_calls_itself_version_1():
    assert "beta" in S.ENGINE_VERSION and not S.ENGINE_VERSION.startswith("1")
    for f in ("index.html", "app.html", "project.html", "bi.html", "README.md", "assets/i18n.js", "tools/make_routes.py"):
        assert not re.search(r"v1\.0|Shiftproof 1\.0", read(f)), f


# ---- the site

def test_the_site_uses_the_levels_of_the_engine():
    got = js("import('./assets/levels.js').then((m) => console.log(JSON.stringify(m.LEVELS)))")
    want = {f"{a}>{b}": S.level(a, b) for a in SOURCES for b in TARGETS if a != b and S.level(a, b) != "experimental"}
    assert got == want


def test_the_converter_shows_the_level():
    for page, script in (("app.html", "assets/app.js"), ("project.html", "assets/project.js")):
        assert 'id="level"' in read(page) and "showLevel(" in read(script), page
    assert "level experimental" in read("bi.html")


def test_the_landing_promises_what_the_product_does():
    for f in ("index.html", "app.html", "assets/i18n.js", "README.md", "quiz.html"):
        text = read(f)
        for claim in ("Seamlessly", "any direction", "Any engine to any engine", "from any engine to any engine", "Ninguém percebe",
                      "em qualquer direção", "qualquer banco para qualquer banco"):
            assert claim not in text, (f, claim)
    page = read("index.html")
    n = {k: sum(S.level(a, b) == k for a in S.DIALECTS for b in S.DIALECTS if a != b) for k in ("verified", "beta", "experimental")}
    for k, v in n.items():
        assert re.search(rf'data-level="{k}"[^>]*>\s*<b>{v}</b>', page), (k, v)
    for a in S.DIALECTS:
        for b in S.DIALECTS:
            if S.level(a, b) == "verified":
                assert f"from={a}&amp;to={b}\">" in page.split('data-level="verified"')[1].split('data-level="beta"')[0], (a, b)
    legacy = page.split('id="legacy"')[1].split("</section>")[0]
    for title in ("leg.cobol", "leg.sap", "leg.bi"):
        assert re.search(rf'data-i18n="{re.escape(title)}">[^<]*</span> <span class="level experimental"', legacy), title


def test_the_examples_on_the_landing_are_real_output():
    got = js("""import fs from 'fs';
        const s = fs.readFileSync('assets/landing.js', 'utf8');
        const pick = (name) => { const a = s.indexOf(`const ${name} = [`); return eval(s.slice(s.indexOf('[', a), s.indexOf('\\n  ];', a) + 4)); };
        console.log(JSON.stringify({ routes: pick('ROUTES'), ex: pick('EX') }));""")
    for r in got["routes"] + got["ex"]:
        assert r["l"] == S.level(r["from"], r["to"]) != "experimental", r
    flat = lambda s: re.sub(r"\s+", " ", s).replace("( ", "(").strip()  # noqa: E731
    for x in got["ex"]:
        it = json.loads(S.convert(x["src"], json.dumps({"source": x["from"], "target": x["to"]})))["items"][0]
        assert it["status"] != "error" and flat(it["target_sql"]) == flat(x["dst"]), it["target_sql"]


def test_the_main_text_is_in_the_html():
    for page in ("index.html", "app.html", "project.html", "bi.html", "demo.html", "privacy.html", "thanks.html"):
        empty = re.findall(r'<(\w+)[^>]*\bdata-i18n(?:-html)?="([\w.]+)"[^>]*>\s*</\1>', read(page))
        assert not empty, (page, empty)
    assert js("import('./tools/fill_html.mjs').then((m) => console.log(JSON.stringify(m.stale())))") == []


def test_one_build_number_everywhere():
    files = [f for ext in ("*.html", "assets/*.js", "assets/*.css", "tools/*.py", "routes/**/*.html") for f in glob.glob(os.path.join(ROOT, ext), recursive=True)]
    found = {}
    for f in files:
        for b in re.findall(r'(?:\?b=|BUILD = ")(\d{8}[a-z])', open(f, encoding="utf-8").read()):
            found.setdefault(b, os.path.relpath(f, ROOT))
    assert len(found) == 1, found


# ---- route pages, sitemap, old names

def test_route_pages_say_their_level_and_only_tested_routes_are_in_the_sitemap():
    urls = re.findall(r"<loc>[^<]*/routes/(?:pt/)?([a-z]+)-to-([a-z]+)\.html</loc>", read("sitemap.xml"))
    assert ("trino", "spark") in urls
    pages = {tuple(os.path.basename(f)[:-5].split("-to-")) for f in glob.glob(os.path.join(ROOT, "routes", "*-to-*.html"))}
    assert set(urls) == {(a, b) for a, b in pages if S.level(a, b) != "experimental"}
    for sub in ("", "pt/"):
        for a, b in pages:
            text = read(f"routes/{sub}{a}-to-{b}.html")
            assert f'class="level {S.level(a, b)}"' in text, (a, b)
            assert ("noindex" in text) == (S.level(a, b) == "experimental"), (a, b)


def test_the_old_names_redirect_and_are_not_in_any_sitemap():
    for old in ("sqlparity", "sparkport"):
        for f in glob.glob(os.path.join(SITE, old, "*.html")):
            text = open(f, encoding="utf-8").read()
            assert "../shiftproof/" in text and 'http-equiv="refresh"' in text and "noindex" in text, f
        for m in (os.path.join(SITE, "sitemap.xml"), os.path.join(ROOT, "sitemap.xml")):
            assert old not in open(m, encoding="utf-8").read()


# ---- open-source Spark stands in for Databricks, so what only Databricks has is not a refusal

def test_a_databricks_only_clause_is_not_refused_by_open_source_spark(monkeypatch):
    class E(Exception):
        def __init__(self, code):
            super().__init__(code)
            self.code = code

        def getCondition(self):
            return self.code
    q = "SELECT a FROM t QUALIFY ROW_NUMBER() OVER (ORDER BY a) = 1"
    assert prepare._refused("spark", E("PARSE_SYNTAX_ERROR"), q, "databricks") is None
    assert prepare._refused("spark", E("UNRESOLVED_ROUTINE"), "SELECT AI_QUERY(a) FROM t", "databricks") is None
    assert prepare._refused("spark", E("PARSE_SYNTAX_ERROR"), "SELECT a FROM t WHERE a @> b", "databricks")
    assert prepare._refused("spark", E("PARSE_SYNTAX_ERROR"), q, "spark")

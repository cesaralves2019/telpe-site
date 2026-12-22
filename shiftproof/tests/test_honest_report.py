"""The assessment may not promise more than the check after the conversion saw (external review, Dec 2026, phase 3)."""
import csv
import io
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import shiftproof as S  # noqa: E402

# the review's case: neither view runs on PostgreSQL
BROKEN = ("CREATE VIEW a AS SELECT id, SYS_CONNECT_BY_PATH(name, '/') AS p FROM emp START WITH boss IS NULL CONNECT BY PRIOR id = boss;\n"
          "CREATE VIEW b AS SELECT ROWNUM AS r, id FROM emp;")


def project(sql, src, dst, lang="en"):
    return json.loads(S.convert_project(json.dumps([{"path": "a.sql", "text": sql}]), json.dumps({"source": src, "target": dst, "lang": lang})))


def content(r, name):
    return next(f["content"] for f in r["files"] if f["path"].endswith(name))


def test_views_that_do_not_run_are_zero_percent_ready():
    r = project(BROKEN, "oracle", "postgres")
    s = r["summary"]
    assert (s["readiness"], s["auto"], s["manual"]) == (0, 0, 2) and s["hours"] >= 6
    assert r["executive"]["risk"] == "high" and r["per_file"][0]["readiness"] == 0
    assert r["executive"]["headline"].startswith("0 of 2 statements")


def test_only_what_passed_the_check_counts_as_ready():
    # one clean, one with a warning: the warning is not half ready
    r = project("CREATE VIEW a AS SELECT id FROM t;\nCREATE VIEW b AS SELECT x / y AS r FROM t;", "postgres", "mysql")
    assert [it["status"] for it in r["items"]] == ["clean", "warning"]
    assert r["summary"]["readiness"] == 50 and r["summary"]["review"] == 1


def test_not_verified_has_its_own_count_and_rate_and_is_never_ready():
    r = project("CREATE VIEW a AS SELECT id FROM t;\nCREATE VIEW b AS SELECT id FROM u;", "mysql", "bigquery")
    s = r["summary"]
    assert (s["readiness"], s["unverified"], s["review"], s["auto"]) == (0, 2, 0, 0)
    assert s["hours"] == 2 * S.EFFORT["unverified"]
    assert r["executive"]["risk"] == "medium" and "end to end" in r["executive"]["why"]
    md = content(r, "assessment.md")
    assert "| Not verified (route without end-to-end tests) | 2 (100%) |" in md


def test_hours_are_a_range_and_called_an_estimate():
    for lang, word in (("en", "estimate"), ("pt", "estimativa")):
        r = project(BROKEN, "oracle", "postgres", lang)
        s, ex = r["summary"], r["executive"]
        assert s["hours_low"] < s["hours"] < s["hours_high"] and ex["days_low"] < ex["days_high"]
        assert word in ex["headline"].lower()
        span = ("3 to 12 h" if lang == "en" else "3 a 12 h")
        assert span in content(r, "assessment.md")
        assert all(not p["hours"] or p["hours_low"] < p["hours_high"] for p in ex["phases"])
        assert all(f["hours_low"] < f["hours_high"] for f in r["per_file"])


def test_the_csv_says_what_passed_and_gives_the_range():
    rows = list(csv.DictReader(io.StringIO(content(project(BROKEN + "\nCREATE VIEW c AS SELECT id FROM t;", "oracle", "postgres"), "assessment.csv"))))
    assert [x["passed_check"] for x in rows] == ["no", "no", "yes"]
    assert (rows[0]["est_hours_low"], rows[0]["est_hours_high"]) == ("1.5", "6.0")


@pytest.mark.parametrize("lang", ["en", "pt"])
def test_the_old_promises_are_gone(lang):
    r = project("CREATE VIEW a AS SELECT id FROM t;", "oracle", "postgres", lang)
    text = json.dumps(r, ensure_ascii=False)
    with open(os.path.join(HERE, "..", "assets", "i18n.js"), encoding="utf-8") as fh:
        text += fh.read()
    for claim in ("of the work from", "is done by Shiftproof", "was converted and checked", "statement is converted and checked",
                  "é feito pelo Shiftproof", "foi convertido e conferido", "comando é convertido e conferido"):
        assert claim not in text, claim


def test_nothing_to_convert_is_not_a_hundred_percent():
    assert project("-- only a comment", "oracle", "postgres")["summary"]["readiness"] is None


def test_the_page_shows_ranges_and_the_not_verified_share():
    with open(os.path.join(HERE, "..", "assets", "project.js"), encoding="utf-8") as fh:
        js = fh.read()
    assert "s.unverified" in js and "_low" in js and 'span(ex, "days")' in js
    assert "s.hours}" not in js and "f.hours}" not in js and "ex.days " not in js

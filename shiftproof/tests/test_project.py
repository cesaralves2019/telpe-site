"""Whole-project conversion: every file keeps its place, the deliverables cover all files together."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import shiftproof  # noqa: E402

FIX = os.path.join(HERE, "fixtures")


def read(name):
    return open(os.path.join(FIX, name), encoding="utf-8").read()


def project(files, **opts):
    return json.loads(shiftproof.convert_project(json.dumps(files), json.dumps(opts)))


def test_files_keep_their_folders_and_deliverables_cover_everything():
    files = [{"path": "views/a.sql", "text": "CREATE VIEW s.a AS SELECT id, tags[1] AS t FROM s.raw"},
             {"path": "views/sub/b.sql", "text": "CREATE VIEW s.b AS SELECT id, COUNT(*) AS n FROM s.a GROUP BY id"}]
    r = project(files, source="athena", target="spark", output="dbt")
    paths = [f["path"] for f in r["files"]]
    assert "converted/views/a.sql" in paths and "converted/views/sub/b.sql" in paths
    assert any(p.startswith("output/models/") for p in paths)
    assert {"shiftproof_checks.sql", "shiftproof_assessment.md", "shiftproof_assessment.csv", "shiftproof_report.md"} <= set(paths)
    assert r["summary"]["files"] == 2 and r["summary"]["statements"] == 2
    # b reads a, so the dependency order crosses files
    checks = next(f["content"] for f in r["files"] if f["path"] == "shiftproof_checks.sql")
    assert checks.index("s.a") < checks.index("s.b")


def test_no_statement_limit_and_hardest_file_first():
    many = ";\n".join(f"SELECT {i} AS x" for i in range(12))
    files = [{"path": "easy.sql", "text": many}, {"path": "hard.sql", "text": "SELECT sum(a) / count(*) AS r FROM t"}]
    r = project(files, source="athena", target="spark", limit=3)
    assert r["summary"]["statements"] == 13
    assert r["per_file"][0]["path"] == "hard.sql"
    assert r["per_file"][0]["status"] == "warning"


def test_cobol_programs_are_rewritten_in_place():
    r = project([{"path": "src/LOANS.cbl", "text": read("cobol_to_oracle.cbl")}], source="cobol", target="oracle")
    paths = [f["path"] for f in r["files"]]
    assert "converted/src/LOANS.cbl" in paths
    assert not any(p.startswith("output/") for p in paths)


def test_bteq_files_become_sql_files():
    r = project([{"path": "jobs/load.bteq", "text": read("teradata_to_snowflake.sql")}], source="teradata", target="snowflake")
    assert "converted/jobs/load.sql" in [f["path"] for f in r["files"]]
    assert 0 <= r["summary"]["readiness"] <= 100 and r["summary"]["hours"] > 0


def test_empty_project():
    r = project([], source="athena", target="spark")
    assert r["summary"]["files"] == 0 and r["summary"]["statements"] == 0


def test_findings_that_need_a_person_are_listed_per_file():
    files = [{"path": "a.sql", "text": "SELECT sum(a) / count(*) AS r FROM t"}, {"path": "b.sql", "text": "SELECT 1 AS x"}]
    r = project(files, source="athena", target="spark")
    by = {f["path"]: f for f in r["per_file"]}
    assert by["b.sql"]["findings"] == []
    assert by["a.sql"]["findings"] and all(f["level"] in ("error", "warning") and f["en"] and f["pt"] for f in by["a.sql"]["findings"])


def test_executive_summary_for_decision_makers():
    import json as _j
    import shiftproof as _S
    files = [{"path": "a.sql", "text": "CREATE VIEW a AS SELECT x / y AS r, status FROM t WHERE status LIKE 'A%'"},
             {"path": "b.sql", "text": "CREATE PROCEDURE p AS BEGIN UPDATE t SET x = 1; END"},
             {"path": "c.sql", "text": "CREATE VIEW c AS SELECT id FROM t"}]
    for lang, word in (("en", "working days"), ("pt", "dias úteis")):
        r = _j.loads(_S.convert_project(_j.dumps(files), _j.dumps({"source": "tsql", "target": "databricks", "lang": lang})))
        ex = r["executive"]
        assert ex["risk"] in ("low", "medium", "high") and word in ex["headline"]
        assert ex["phases"][0]["hours"] is not None and len(ex["phases"]) >= 4
        assert {t["key"] for t in ex["themes"]} & {"numbers", "text", "procedural"}
        md = [f for f in r["files"] if f["path"] == "shiftproof_assessment.md"][0]["content"]
        assert ("Executive summary" if lang == "en" else "Resumo executivo") in md

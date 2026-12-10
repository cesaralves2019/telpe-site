"""The command line (engine/cli.py), as CI would run it."""
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(__file__)
CLI = os.path.join(HERE, "..", "engine", "cli.py")
FIX = os.path.join(HERE, "fixtures")
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import shiftproof  # noqa: E402


def cli(*args, stdin=None, env=None):
    e = dict(os.environ, **(env or {}))
    e.pop("GITHUB_STEP_SUMMARY", None) if not env or "GITHUB_STEP_SUMMARY" not in env else None
    return subprocess.run([sys.executable, CLI, *args], input=stdin, capture_output=True, text=True, env=e)


def test_engines_lists_all():
    r = cli("engines")
    assert r.returncode == 0
    for k in list(shiftproof.DIALECTS) + ["pyspark"]:
        assert k in r.stdout


def test_check_exit_codes(tmp_path):
    f = tmp_path / "v.sql"
    f.write_text("CREATE VIEW s.v AS SELECT SUM(a) / COUNT(*) AS x FROM s.t")
    ok = cli("check", "--from", "athena", "--to", "spark", str(f))
    assert ok.returncode == 0 and "Shiftproof report" in ok.stdout
    strict = cli("check", "--from", "athena", "--to", "spark", "--fail-on", "warning", str(f))
    assert strict.returncode == 1
    never = cli("check", "--from", "athena", "--to", "spark", "--fail-on", "never", str(f))
    assert never.returncode == 0


def test_check_fails_on_parse_error(tmp_path):
    (tmp_path / "bad.sql").write_text("SELECT FROM WHERE (")
    r = cli("check", "--from", "postgres", "--to", "duckdb", str(tmp_path))
    assert r.returncode == 1 and "error" in r.stdout


def test_check_json_and_stdin():
    r = cli("check", "--from", "mysql", "--to", "postgres", "--json", "-", stdin="SELECT IFNULL(a, 1) FROM t")
    assert r.returncode == 0
    data = json.loads(r.stdout)
    assert "COALESCE" in data["items"][0]["target_sql"]


def test_check_writes_github_step_summary(tmp_path):
    summary = tmp_path / "summary.md"
    r = cli("check", "--from", "trino", "--to", "spark", os.path.join(FIX, "trino_to_spark.sql"),
            env={"GITHUB_STEP_SUMMARY": str(summary)})
    assert r.returncode == 0
    assert "web.visits" in summary.read_text()


def test_convert_writes_files_and_checks(tmp_path):
    out = tmp_path / "out"
    r = cli("convert", "--from", "snowflake", "--to", "databricks", "--output", "dbt", "--checks",
            os.path.join(FIX, "snowflake_to_databricks.sql"), "--out", str(out))
    assert r.returncode == 0, r.stderr
    names = {os.path.relpath(os.path.join(d, f), out) for d, _, fs in os.walk(out) for f in fs}
    assert {"models/latest_orders.sql", "models/sources.yml", "shiftproof_checks.sql", "shiftproof_report.md"} <= names


def test_convert_folder_glob_pyspark(tmp_path):
    out = tmp_path / "o"
    r = cli("convert", "--from", "pyspark", "--to", "athena", FIX, "--out", str(out))
    assert r.returncode == 0, r.stderr
    assert (out / "shiftproof_athena_deploy.py").exists()


def test_missing_input_is_usage_error(tmp_path):
    r = cli("check", "--from", "athena", "--to", "spark", str(tmp_path / "nope.sql"))
    assert r.returncode != 0 and "no such file" in r.stderr


@pytest.mark.parametrize("lang,word", [("en", "statement"), ("pt", "instru")])
def test_report_languages(lang, word):
    r = cli("report", "--from", "athena", "--to", "spark", "--lang", lang, "-",
            stdin="CREATE VIEW s.v AS SELECT a FROM awsdatacatalog.s.t")
    assert r.returncode == 0 and word in r.stdout


def test_assess_writes_csv(tmp_path):
    csv = tmp_path / "inv.csv"
    r = cli("assess", "--from", "teradata", "--to", "snowflake", os.path.join(FIX, "teradata_to_snowflake.sql"), "--csv", str(csv))
    assert r.returncode == 0 and "Readiness score" in r.stdout and r.stderr == ""
    assert csv.read_text().startswith("name,kind,line")


def test_convert_cobol_program_per_file(tmp_path):
    out = tmp_path / "m"
    r = cli("convert", "--from", "cobol", "--to", "postgres", os.path.join(FIX, "cobol_to_oracle.cbl"), "--out", str(out))
    assert r.returncode == 0, r.stderr
    prog = (out / "cobol_to_oracle.cbl").read_text()
    assert "EXEC SQL" in prog and "COALESCE(BALANCE, 0)" in prog
    assert (out / "cobol_to_oracle_report.md").exists()

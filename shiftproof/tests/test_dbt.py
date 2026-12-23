"""dbt projects: models and macros converted with the Jinja kept, the rest copied, the result still a dbt project."""
import json
import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import cli  # noqa: E402
import shiftproof as S  # noqa: E402

SHOP = os.path.join(HERE, "dbt", "shop")


def files(root=SHOP, prefix="shop/"):
    out = []
    for r, _, names in os.walk(root):
        for n in names:
            p = os.path.join(r, n)
            out.append({"path": prefix + os.path.relpath(p, root).replace(os.sep, "/"), "text": open(p, encoding="utf-8").read()})
    return out


def run(src="snowflake", dst="duckdb"):
    return json.loads(S.convert_project(json.dumps(files()), json.dumps({"source": src, "target": dst})))


def by_path(r):
    return {f["path"]: f["content"] for f in r["files"]}


def test_a_dbt_project_is_recognised_and_every_file_comes_back():
    r = run()
    assert r["output"] == "dbt_project" and r["dbt"] == {"project": "shop", "adapter": "duckdb"}
    paths = set(by_path(r))
    assert {"converted/shop/" + f["path"][5:] for f in files()} <= paths
    assert {"shiftproof_checks.sql", "shiftproof_profiles_example.yml", "shiftproof_report.md"} <= paths
    assert by_path(r)["converted/shop/seeds/raw_orders.csv"] == open(os.path.join(SHOP, "seeds", "raw_orders.csv")).read()


def test_model_sql_is_converted_and_jinja_is_kept_exactly():
    m = by_path(run())["converted/shop/models/staging/stg_orders.sql"]
    assert m.startswith("{{ config(materialized='view') }}\n-- orders cleaned\n")
    assert "iff(" not in m and "try_to_date" not in m and "CASE WHEN" in m
    assert "'{{ var(\"region\", \"eu\") }}'" in m and "{{ ref('raw_orders') }}" in m


def test_incremental_block_stays_around_the_where():
    m = by_path(run())["converted/shop/models/marts/fct_daily.sql"]
    a, w, b = m.index("{% if is_incremental() %}"), m.index("WHERE"), m.index("{% endif %}")
    assert a < w < m.index("{{ this }}") < b < m.index("GROUP BY")


def test_for_loop_is_kept_whole_and_flagged():
    r = run()
    m = by_path(r)["converted/shop/models/marts/pivot.sql"]
    assert "{% for s in ['A','B'] %}" in m and "{% endfor %}" in m and m.startswith("SELECT")
    st = next(p for p in r["per_file"] if p["path"].endswith("pivot.sql"))
    assert st["status"] == "warning" and "for" in st["findings"][0]["en"]


def test_too_dynamic_is_kept_as_written_and_marked_manual():
    r = run()
    assert by_path(r)["converted/shop/models/marts/weird.sql"] == open(os.path.join(SHOP, "models", "marts", "weird.sql")).read()
    st = next(p for p in r["per_file"] if p["path"].endswith("weird.sql"))
    assert st["status"] == "error" and st["readiness"] == 0
    assert r["per_file"][0]["path"].endswith("weird.sql")          # hardest first


def test_macros_converted_and_the_new_database_gets_its_own_version():
    m = by_path(run())["converted/shop/macros/money.sql"]
    assert "ROUND({{ col }} / 100, 2)" in m
    assert "{% macro snowflake__safe_div(a, b) %}\n    div0({{ a }}, {{ b }})" in m     # the old version is left alone
    assert "{% macro duckdb__safe_div(a, b) %}" in m and "div0" not in m.split("duckdb__safe_div")[1]


def test_parity_checks_are_written_per_model():
    checks = by_path(run())["shiftproof_checks.sql"]
    assert "-- ==== stg_orders" in checks and "-- ==== fct_daily" in checks and "{{" not in checks


def test_mask_and_unmask_refuse_moved_control_tags():
    masked, tags = S._mask("select a {% if x %} , b {% endif %} from {{ ref('t') }}")
    assert S._unmask(masked, tags) == "select a {% if x %} , b {% endif %} from {{ ref('t') }}"
    swapped = masked.replace("/* __jinja_0__ */", "@@").replace("/* __jinja_1__ */", "/* __jinja_0__ */").replace("@@", "/* __jinja_1__ */")
    assert S._unmask(swapped, tags) is None
    # an expression that leaves its {% if %} block changes the meaning too
    out_of_block = masked.replace(" , b /* __jinja_1__ */", " /* __jinja_1__ */ , b")
    assert S._unmask(out_of_block.replace("from __jinja_2__", "from x").replace("/* __jinja_0__ */", "/* __jinja_0__ */ __jinja_2__"), tags) is None


def test_plain_projects_are_not_treated_as_dbt():
    r = json.loads(S.convert_project(json.dumps([{"path": "a.sql", "text": "SELECT 1 AS x"}, {"path": "notes.md", "text": "# hi"}]),
                                     json.dumps({"source": "athena", "target": "spark"})))
    assert "dbt" not in r and [p["path"] for p in r["per_file"]] == ["a.sql"]


def test_cli_writes_the_project(tmp_path, capsys):
    assert cli.main(["dbt", SHOP, "--from", "snowflake", "--to", "duckdb", "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "dbt_project.yml").exists() and (tmp_path / "out" / "macros" / "money.sql").exists()
    assert "dbt project migration" in capsys.readouterr().out
    assert cli.main(["dbt", str(tmp_path), "--from", "snowflake", "--to", "duckdb"]) == 2


def test_the_converted_project_builds_with_dbt(tmp_path):
    """The real proof: dbt-duckdb builds the converted project. Runs when SHIFTPROOF_DBT points at a dbt
    with the duckdb adapter (python -m venv v && v/bin/pip install dbt-duckdb)."""
    dbt = os.environ.get("SHIFTPROOF_DBT") or shutil.which("dbt")
    if not dbt:
        pytest.skip("dbt is not installed")
    out = tmp_path / "shop"
    shutil.copytree(SHOP, tmp_path / "src")
    os.remove(tmp_path / "src" / "models" / "marts" / "weird.sql")    # kept for a person on purpose: it does not compile
    assert cli.main(["dbt", str(tmp_path / "src"), "--from", "snowflake", "--to", "duckdb", "--out", str(out)]) == 0
    (tmp_path / "profiles.yml").write_text(f"shop:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: {tmp_path}/shop.duckdb\n")
    env = dict(os.environ, DO_NOT_TRACK="1")
    for _ in range(2):    # the second run takes the incremental branch
        p = subprocess.run([dbt, "build", "--profiles-dir", str(tmp_path)], cwd=out, capture_output=True, text=True, env=env)
        assert p.returncode == 0, p.stdout[-2000:]


def one_model(sql):
    r = json.loads(S.convert_dbt(json.dumps([{"path": "models/m.sql", "text": sql}]), json.dumps({"source": "duckdb", "target": "postgres"})))
    return next(f["content"] for f in r["files"] if f["path"].endswith("m.sql"))


def test_a_macro_after_the_table_is_not_taken_for_an_alias():
    # found by the corpus: FROM {{ ref() }} {{ macro() }}, where the macro writes the WHERE
    out = one_model("select ds from {{ ref('orders') }}\n{{ only_new('ds') }}\n")
    assert "{{ ref('orders') }} {{ only_new('ds') }}" in out and "AS {{" not in out
    assert "AS {{ var('alias') }}" in one_model("select ds from {{ ref('orders') }} as {{ var('alias') }}\n")

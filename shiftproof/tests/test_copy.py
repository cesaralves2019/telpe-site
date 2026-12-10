"""Data copy (Pro): the kit of native scripts, and the direct copy between two real databases."""
import datetime
import decimal
import json
import os
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import cli  # noqa: E402
import copydata as C  # noqa: E402
import shiftproof as S  # noqa: E402
from test_verify import _keys  # noqa: E402


def kit(tables, **o):
    return json.loads(S.copy_kit(json.dumps(tables), json.dumps(o)))


def test_snowflake_to_databricks_kit_uses_the_native_route():
    k = kit(["raw.orders", "raw.cust", "raw.orders"], source="snowflake", target="databricks", stage="s3://b/sp")
    files = {f["path"]: f["content"] for f in k["files"]}
    assert k["native"] and k["tables"] == ["raw.orders", "raw.cust"] and k["stage"] == "s3://b/sp/"
    assert "COPY INTO 's3://b/sp/raw_orders/'\n  FROM raw.orders" in files["copy/01_unload_snowflake.sql"]
    load = files["copy/02_load_databricks.sql"]
    assert load.count("CREATE SCHEMA IF NOT EXISTS raw;") == 1 and "FILEFORMAT = PARQUET" in load and "mergeSchema" in load
    assert files["copy/tables.txt"] == "raw.orders\nraw.cust\n"
    assert "cli.py copy --from snowflake --to databricks" in files["copy/README.md"]


def test_routes_without_a_bulk_path_get_the_direct_copy_only():
    k = kit(["public.t"], source="postgres", target="snowflake")
    assert not k["native"] and [f["path"] for f in k["files"]] == ["copy/tables.txt", "copy/README.md"]


@pytest.mark.parametrize("src,dst,un,ld", [("bigquery", "snowflake", "EXPORT DATA", "INFER_SCHEMA"),
                                           ("redshift", "databricks", "UNLOAD (", "COPY INTO"),
                                           ("athena", "duckdb", "UNLOAD (SELECT", "read_parquet"),
                                           ("databricks", "bigquery", "INSERT OVERWRITE DIRECTORY", "LOAD DATA OVERWRITE")])
def test_each_cloud_has_its_own_words(src, dst, un, ld):
    files = {f["path"]: f["content"] for f in kit(["s.t"], source=src, target=dst)["files"]}
    assert un in files[f"copy/01_unload_{src}.sql"] and ld in files[f"copy/02_load_{dst}.sql"]


def test_projects_list_the_tables_they_read():
    r = json.loads(S.convert_project(json.dumps([{"path": "a.sql", "text": "CREATE VIEW m.v AS SELECT x FROM raw.o JOIN raw.c USING (id)"},
                                                {"path": "b.sql", "text": "CREATE VIEW m.w AS SELECT x FROM m.v"}]),
                                     json.dumps({"source": "snowflake", "target": "databricks"})))
    assert r["inputs"] == ["raw.o", "raw.c"]
    files = [{"path": "p/dbt_project.yml", "text": "name: p"},
             {"path": "p/models/src.yml", "text": "version: 2\nsources:\n  - name: raw\n    schema: landing\n    tables:\n      - name: orders\n"},
             {"path": "p/models/a.sql", "text": "select * from {{ source('raw', 'orders') }} join ext.lookup using (id)"},
             {"path": "p/models/b.sql", "text": "select * from {{ ref('a') }}"}]
    r = json.loads(S.convert_project(json.dumps(files), json.dumps({"source": "snowflake", "target": "databricks"})))
    assert r["inputs"] == ["landing.orders", "ext.lookup"]


def test_column_types_come_from_the_values():
    t = lambda vals: C._type(vals).sql("duckdb")
    assert t([1, 2, None]) == "BIGINT" and t([1.5, 2]) == "DOUBLE" and t([None]) == "TEXT"
    assert t([decimal.Decimal("1.25"), 3]) == "DECIMAL(38, 2)" and t([True, False]) == "BOOLEAN"
    assert t([datetime.date(2026, 1, 1)]) == "DATE" and t([datetime.datetime(2026, 1, 1, 9)]) == "TIMESTAMP"


def _old(path, n=12345):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE orders (id INTEGER, amt REAL, name TEXT)")
    c.executemany("INSERT INTO orders VALUES (?, ?, ?)", [(i, i * 1.5, None if i % 3 == 0 else f"n{i}") for i in range(n)])
    c.commit()
    c.close()


def test_copy_needs_pro(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SHIFTPROOF_LICENSE", raising=False)
    assert cli.main(["copy", "--from", "sqlite", "--to", "sqlite", "--tables", "orders", "--kit", str(tmp_path)]) == 2
    assert "Pro" in capsys.readouterr().err


def test_direct_copy_moves_every_row_and_verify_agrees(tmp_path, monkeypatch, capsys):
    import license as L
    pub, tok = _keys(tmp_path)
    monkeypatch.setattr(L, "PUBLIC_KEY", pub)
    monkeypatch.setenv("SHIFTPROOF_LICENSE", tok)
    _old(tmp_path / "old.db")
    new = tmp_path / "new.db"
    argv = ["copy", "--from", "sqlite", "--to", "sqlite", "--tables", "orders",
            "--source-url", f"sqlite:///{tmp_path / 'old.db'}", "--target-url", f"sqlite:///{new}"]
    assert cli.main(argv) == 0
    assert "| `orders` | 12345 | 12345 | ✅ |" in capsys.readouterr().out
    assert cli.main(argv + ["--replace"]) == 0                    # again, from scratch
    (tmp_path / "q.sql").write_text("SELECT id, amt, name FROM orders")
    assert cli.main(["verify", str(tmp_path / "q.sql"), "--from", "sqlite", "--to", "sqlite", "--baseline", "",
                     "--source-url", f"sqlite:///{tmp_path / 'old.db'}", "--target-url", f"sqlite:///{new}"]) == 0
    # the kit from the command line
    assert cli.main(["copy", "--from", "snowflake", "--to", "databricks", "--tables", "a.b,c.d", "--kit", str(tmp_path / "kit")]) == 0
    assert (tmp_path / "kit" / "02_load_databricks.sql").exists()


def test_direct_copy_to_another_engine(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    import license as L
    pub, tok = _keys(tmp_path)
    monkeypatch.setattr(L, "PUBLIC_KEY", pub)
    monkeypatch.setenv("SHIFTPROOF_LICENSE", tok)
    _old(tmp_path / "old.db", n=777)
    new = tmp_path / "new.duckdb"
    assert cli.main(["copy", "--from", "sqlite", "--to", "duckdb", "--tables", "orders",
                     "--source-url", f"sqlite:///{tmp_path / 'old.db'}", "--target-url", f"duckdb:///{new}"]) == 0
    con = duckdb.connect(str(new), read_only=True)
    assert con.execute("SELECT COUNT(*), SUM(amt), COUNT(name) FROM orders").fetchone() == (777, sum(i * 1.5 for i in range(777)), 777 - 259)

"""Rules found by running real engines side by side (test_live_engines.py): LIKE case and ROUND."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine"))
import shiftproof as S  # noqa: E402


def one(sql, a, b):
    it = json.loads(S.convert(sql, json.dumps({"source": a, "target": b})))["items"][0]
    return it["target_sql"], {f["code"] for f in it["findings"]}


def test_like_from_case_insensitive_is_rewritten():
    sql, codes = one("SELECT COUNT(*) FROM o WHERE status LIKE 'a%'", "sqlite", "duckdb")
    assert "LOWER(status) LIKE LOWER('a%')" in sql and "like_case" in codes


def test_like_into_case_insensitive_is_flagged():
    sql, codes = one("SELECT 1 FROM o WHERE s LIKE 'a%'", "postgres", "mysql")
    assert "LOWER" not in sql and "like_case_warn" in codes


def test_like_same_rules_untouched():
    sql, codes = one("SELECT 1 FROM o WHERE s LIKE 'a%'", "postgres", "duckdb")
    assert "LOWER" not in sql and not codes & {"like_case", "like_case_warn"}


def test_text_equality_from_mysql_is_flagged():
    _, codes = one("SELECT 1 FROM o WHERE s = 'A'", "mysql", "postgres")
    assert "collation_eq" in codes


def test_round_of_computed_value_across_spark():
    _, codes = one("SELECT ROUND(AVG(x) / 100.0, 2) FROM o", "duckdb", "spark")
    assert "round_float" in codes
    _, codes = one("SELECT ROUND(CAST(AVG(x) / 100.0 AS DECIMAL(18, 4)), 2) FROM o", "duckdb", "spark")
    assert "round_float" not in codes
    _, codes = one("SELECT ROUND(AVG(x) / 100.0, 2) FROM o", "duckdb", "postgres")
    assert "round_float" not in codes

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


def test_round_of_computed_value_between_double_and_decimal_engines():
    for dst in ("spark", "postgres", "trino"):
        _, codes = one("SELECT ROUND(AVG(x) / 100.0, 2) FROM o", "duckdb", dst)
        assert "round_float" in codes, dst
    _, codes = one("SELECT ROUND(CAST(AVG(x) / 100.0 AS DECIMAL(18, 4)), 2) FROM o", "duckdb", "spark")
    assert "round_float" not in codes
    _, codes = one("SELECT ROUND(AVG(x) / 100.0, 2) FROM o", "duckdb", "sqlite")
    assert "round_float" not in codes


def test_bare_decimal_gets_the_source_precision():
    sql, codes = one("SELECT CAST(x AS NUMERIC) FROM o", "postgres", "mysql")
    assert "DECIMAL(38, 10)" in sql and "decimal_unbounded" in codes
    sql, codes = one("SELECT CAST(x AS DECIMAL) FROM o", "mysql", "duckdb")
    assert "DECIMAL(10, 0)" in sql and "decimal_default" in codes
    sql, codes = one("SELECT CAST(x AS DECIMAL) FROM o", "spark", "mysql")
    assert "decimal_default" not in codes


def test_division_rules_from_real_engines():
    _, codes = one("SELECT SUM(a) / COUNT(*) FROM o", "trino", "postgres")
    assert "sum_div" in codes
    _, codes = one("SELECT a / b FROM o", "duckdb", "mysql")
    assert "mysql_div_scale" in codes
    _, codes = one("SELECT a / b FROM o", "duckdb", "spark")
    assert not codes & {"sum_div", "mysql_div_scale"}


def test_grouping_text_across_mysql_is_flagged():
    _, codes = one("SELECT status, COUNT(*) FROM o GROUP BY status", "postgres", "mysql")
    assert "collation_eq" in codes
    _, codes = one("SELECT status, COUNT(*) FROM o GROUP BY status", "postgres", "duckdb")
    assert "collation_eq" not in codes


def test_mysql_parity_counts_distinct_exactly():
    q, _ = S.fingerprint("v", "SELECT a FROM t", "view", "mysql", "mysql")
    assert "COUNT(DISTINCT CAST(`a` AS BINARY))" in q


def test_round_of_decimal_cast_into_sqlite_is_flagged():
    # SQLite has no DECIMAL: the cast becomes REAL and the rounding is binary again
    _, codes = one("SELECT ROUND(CAST(AVG(x) / 100.0 AS NUMERIC), 2) FROM o", "postgres", "sqlite")
    assert "round_float" in codes

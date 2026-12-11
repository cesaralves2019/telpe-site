"""Rules added in the pre-launch review (Dec 2026): each case changed a result, or failed, without a word."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine"))
import shiftproof as S  # noqa: E402


def conv(sql, src, dst):
    r = json.loads(S.convert(sql, json.dumps({"source": src, "target": dst, "output": "sql"})))
    it = r["items"][0]
    return " ".join(it["target_sql"].split()), {f["code"] for f in it["findings"]}


def test_spark_substr_zero_starts_at_one():
    out, codes = conv("SELECT substr(s, 0, 2) FROM t", "spark", "postgres")
    assert "FROM 1 FOR 2" in out and "substr_zero" in codes
    out, codes = conv("SELECT SUBSTR(s, 0, 2) FROM t", "oracle", "snowflake")
    assert "substr_zero" in codes and ", 0," not in out
    out, codes = conv("SELECT substr(s, 0, 2) FROM t", "spark", "databricks")
    assert "substr_zero" not in codes


def test_tsql_datediff_day_counts_midnights():
    out, codes = conv("SELECT DATEDIFF(day, d1, d2) FROM t", "tsql", "postgres")
    assert "AS DATE" in out and "tsql_datediff_day" in codes
    out, codes = conv("SELECT DATEDIFF(month, d1, d2) FROM t", "tsql", "postgres")
    assert "tsql_datediff" in codes
    _, codes = conv("SELECT DATEDIFF(month, d1, d2) FROM t", "tsql", "snowflake")
    assert "tsql_datediff" not in codes


def test_tsql_len_and_plus():
    out, codes = conv("SELECT LEN(s), s + 'x', 'a' + 'b', 1 + 2 FROM t", "tsql", "postgres")
    assert "LENGTH(RTRIM(s))" in out and "s || 'x'" in out and "'a' || 'b'" in out and "1 + 2" in out
    assert {"tsql_len", "tsql_plus_concat"} <= codes


def test_oracle_empty_string_concat_and_dual():
    out, codes = conv("SELECT a || b FROM t WHERE name = ''", "oracle", "postgres")
    assert "COALESCE(a, '') || COALESCE(b, '')" in out
    assert {"oracle_empty", "oracle_concat_null"} <= codes
    out, codes = conv("SELECT 1 FROM DUAL", "oracle", "postgres")
    assert "DUAL" not in out.upper() and "oracle_dual" in codes
    _, codes = conv("SELECT a || b FROM t", "oracle", "oracle")
    assert "oracle_concat_null" not in codes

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


# second review (16 Dec 2026)

def test_oracle_outer_join_becomes_left_join():
    out, codes = conv("SELECT * FROM a, b WHERE a.id = b.id(+)", "oracle", "postgres")
    assert "LEFT JOIN b ON a.id = b.id" in out and "(+)" not in out and "oracle_outer_join" in codes


def test_oracle_instr_occurrence_and_rownum():
    _, codes = conv("SELECT INSTR(s, 'a', 1, 2) FROM t", "oracle", "postgres")
    assert "instr_occurrence" in codes
    _, codes = conv("SELECT INSTR(s, 'a') FROM t", "oracle", "postgres")
    assert "instr_occurrence" not in codes
    out, codes = conv("SELECT a FROM t WHERE ROWNUM <= 10", "oracle", "postgres")
    assert out.endswith("LIMIT 10") and "ROWNUM" not in out and "rownum_limit" in codes
    _, codes = conv("SELECT a FROM t WHERE ROWNUM <= 5 ORDER BY a", "oracle", "postgres")
    assert "rownum" in codes


def test_negative_substr_counts_from_the_end():
    out, codes = conv("SELECT SUBSTR(s, -3), SUBSTR(s, -4, 2) FROM t", "oracle", "postgres")
    assert "RIGHT(s, 3)" in out and "SUBSTRING(RIGHT(s, 4) FROM 1 FOR 2)" in out and "substr_negative" in codes
    _, codes = conv("SELECT SUBSTR(s, -3) FROM t", "oracle", "snowflake")
    assert "substr_negative" not in codes


def test_tsql_float_and_avg():
    out, codes = conv("SELECT CAST(x AS FLOAT), CAST(y AS FLOAT(10)) FROM t", "tsql", "postgres")
    assert "CAST(x AS DOUBLE PRECISION)" in out and "FLOAT(10)" in out and "tsql_float" in codes
    _, codes = conv("SELECT AVG(qty) FROM t", "tsql", "postgres")
    assert "tsql_avg_int" in codes
    _, codes = conv("SELECT AVG(qty) FROM t", "postgres", "tsql")
    assert "tsql_avg_int" in codes
    _, codes = conv("SELECT AVG(CAST(qty AS DECIMAL(10, 2))) FROM t", "tsql", "postgres")
    assert "tsql_avg_int" not in codes


def test_date_plus_number_is_days():
    out, codes = conv("SELECT CAST('2024-01-01' AS DATE) + 1", "postgres", "sqlite")
    assert "'2024-01-01'" in out and "+ 1" not in out and "date_plus_int" in codes
    out, codes = conv("SELECT CURRENT_DATE - 7", "postgres", "mysql")
    assert "INTERVAL" in out and "date_plus_int" in codes
    _, codes = conv("SELECT CURRENT_DATE + 7", "postgres", "snowflake")
    assert "date_plus_int" not in codes


def test_reverse_direction_text_rules():
    _, codes = conv("SELECT COALESCE(s, '') FROM t", "postgres", "oracle")
    assert "oracle_empty_target" in codes
    _, codes = conv("SELECT a FROM t WHERE s < 'B'", "postgres", "mysql")
    assert "collation_eq" in codes


def test_tsql_weekday_and_hive_syntax():
    out, codes = conv("SELECT DATEPART(weekday, d) FROM t", "tsql", "postgres")
    assert "DAYOFWEEK" not in out and "dow" in codes
    _, codes = conv("SELECT a FROM t LATERAL VIEW explode(arr) x AS e", "spark", "snowflake")
    assert "lateral_view" in codes
    _, codes = conv("INSERT OVERWRITE TABLE x PARTITION (dt='2024') SELECT * FROM y", "hive", "snowflake")
    assert "insert_partition" in codes
    _, codes = conv("SELECT uniqExact(u) FROM t", "clickhouse", "postgres")
    assert "passthrough_function" in codes

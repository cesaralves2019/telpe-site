"""Writes engine/functions.json: the function names each engine has, used to spot a converted statement
that calls something the target does not have.

Asked on the engine itself where one can run (PostgreSQL 16, MySQL 8.4 help tables, Trino, Spark 4.0.1,
DuckDB, SQLite, ClickHouse, Oracle 23ai Free, SQL Server 2022); from the vendor's function reference for
Snowflake, BigQuery and Databricks; from Hive 4.0's FunctionRegistry source for Hive. Names only.
Redshift and Teradata have no list yet: unknown functions are not checked there.

    python3 shiftproof/tools/make_functions.py names.json     (names.json: {"postgres": ["abs", ...], ...})
"""
import json
import os
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine", "functions.json")
# written like functions, but part of the grammar: the engines do not list them
SYNTAX = {
    "*": "cast coalesce nullif exists any all some row",
    "postgres": "greatest least extract trim substring position overlay array grouping xmlelement xmlforest json_object json_array json_arrayagg "
                "json_objectagg merge_action normalize collation any_value unnest generate_series",
    "duckdb": "try_cast greatest least extract trim substring position grouping array struct if ifnull read_csv read_parquet row_number rank "
              "dense_rank ntile lag lead first_value last_value nth_value percent_rank cume_dist unnest grouping_id try",
    "sqlite": "raise row_number rank dense_rank ntile lag lead first_value last_value nth_value percent_rank cume_dist json_each json_tree generate_series",
    "mysql": "extract trim substring position convert if row_number rank dense_rank ntile lag lead first_value last_value nth_value percent_rank "
             "cume_dist json_table grouping any_value regexp_like regexp_instr regexp_replace regexp_substr json_value timestampadd timestampdiff "
             "std stddev stddev_pop stddev_samp var_pop var_samp variance json_arrayagg json_objectagg group_concat avg count max min sum bit_and bit_or bit_xor",
    "trino": "try_cast if try extract trim substring position grouping unnest json_exists json_query json_value json_object json_array json_table "
             "listagg normalize localtimestamp localtime current_timestamp current_time format",
    "spark": "try_cast extract trim substring position overlay lateral percentile_cont percentile_disc listagg string_agg",
    "clickhouse": "try_cast extract trim substring position interval case grouping date_add date_sub date_diff timestamp_add timestamp_sub",
    "oracle": "extract trim listagg xmlagg xmlelement xmltable json_table json_query json_value json_object json_array json_arrayagg json_objectagg "
              "json_exists treat grouping any_value median boolean_and_agg",
    "tsql": "try_cast try_convert convert parse try_parse trim string_split openjson generate_series json_object json_array var varp stdevp grouping "
            "containstable freetexttable contains freetext openquery openrowset current_timestamp",
    "snowflake": "extract trim position flatten table result_scan generator iff",
    "bigquery": "extract trim unnest if ifnull grouping substring offset ordinal safe_offset safe_ordinal struct array range",
    "databricks": "try_cast extract trim substring position overlay",
    "hive": "extract trim substring position overlay if",
}


def main(path):
    names = json.load(open(path, encoding="utf-8"))
    out = {d: " ".join(sorted({n.lower() for n in names[d]} | set(SYNTAX["*"].split()) | set(SYNTAX.get(d, "").split()))) for d in sorted(names)}
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=0)
        fh.write("\n")
    print({d: len(v.split()) for d, v in out.items()})


if __name__ == "__main__":
    main(sys.argv[1])

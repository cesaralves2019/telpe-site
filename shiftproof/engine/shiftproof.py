"""Shiftproof engine: move SQL between data engines (Athena, Spark, Databricks, Snowflake, BigQuery, ...)
and prove the result returns the same answer.

Runs in the browser (Pyodide) and in plain CPython for the tests. Parsing and the base dialect
translation come from sqlglot; this module adds what a migration needs on top: fixes for the
differences sqlglot leaves as they are, a risk report per statement (what can give a different
answer on the target even when the query runs), the order in which views depend on each other,
SQL pulled out of PySpark / AWS Glue job scripts, and ready-to-run outputs (SQL script, dbt
models, AWS Glue job, PySpark script, Databricks notebook, Athena deploy script) and parity checks:
fingerprint queries to run on both engines and compare.

Entry point: convert(text, options_json) -> JSON string.
"""
from __future__ import annotations

import ast
import json
import math
import logging
import re

import sqlglot
from sqlglot import exp
from sqlglot import transforms as sqlglot_transforms
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ErrorLevel, ParseError, TokenError
from sqlglot.tokens import Tokenizer, TokenType

import check
import prepare

ENGINE_VERSION = "1.0.0"
logging.getLogger("sqlglot").setLevel(logging.ERROR)  # unsupported syntax is reported as findings instead

DIALECTS = {
    "athena": "Amazon Athena", "presto": "Presto", "trino": "Trino", "spark": "Spark SQL",
    "databricks": "Databricks", "hive": "Hive", "bigquery": "BigQuery", "snowflake": "Snowflake",
    "redshift": "Amazon Redshift", "postgres": "PostgreSQL", "mysql": "MySQL", "tsql": "SQL Server",
    "oracle": "Oracle", "duckdb": "DuckDB", "clickhouse": "ClickHouse", "sqlite": "SQLite",
    "teradata": "Teradata",
}
PYSPARK = "pyspark"  # source only: a PySpark / AWS Glue job script; its SQL is Spark SQL
# Legacy sources (source only). sqlglot has no Db2 dialect: Db2 SQL is normalised by _db2_normalize
# and then read as PostgreSQL, whose rules are the closest (typed division, FETCH FIRST, ||).
LEGACY = {"db2": "IBM Db2", "cobol": "COBOL + embedded SQL (Db2)"}
PARSE_AS = {"db2": "postgres", "cobol": "postgres"}
# SAP (source only): ABAP programs and classes, CDS views, AMDP, BW routines, read by sap.py into
# standard SQL first. The Dictionary (table definitions) can come with it as context.
SAP = {"abap": "SAP ABAP (ABAP SQL, CDS, AMDP, BW)"}
# SAP as a target: SQL from any source rendered as ABAP SQL and CDS view entities (sap.py).
TARGETS_EXTRA = {"abap": "SAP ABAP (ABAP SQL, CDS)", "pyspark": "PySpark (DataFrame API)"}
# PySpark as a target: everything is converted to Spark SQL first (same checks as Spark), then written as
# DataFrame API code by dataframe.py. Spark SQL is the carrier, so every Spark rule applies.

FAMILY = {"athena": "presto", "presto": "presto", "trino": "presto",
          "spark": "spark", "databricks": "spark", "hive": "spark"}
# A value that cannot be converted fails the query here (others give NULL by default).
STRICT_CAST = {"athena", "presto", "trino", "postgres", "redshift", "bigquery", "snowflake", "duckdb",
               "tsql", "oracle", "clickhouse", "teradata"}

OUTPUTS = {
    "sql": "SQL script",
    "dbt": "dbt models",
    "glue": "AWS Glue job",
    "pyspark": "PySpark script",
    "databricks": "Databricks notebook",
    "athena_deploy": "Athena deploy script",
    "parity": "Parity checks",
    "assessment": "Migration assessment",
    "cobol": "COBOL program with converted SQL",
    "cds": "CDS view entities (ABAP Development Tools)",
    "abap": "ABAP SQL program",
    "dataframe": "PySpark script (DataFrame API)",
    "dataframe_glue": "AWS Glue job (DataFrame API)",
}


# Routes whose rules are tested end to end: a fixture (tests/fixtures), or both engines live in CI
# (tests/test_live_engines.py). Rules work by engine family, so coverage does too.
FIXTURES = {("bigquery", "snowflake"), ("db2", "postgres"), ("hive", "trino"), ("mysql", "postgres"), ("oracle", "postgres"),
            ("postgres", "duckdb"), ("pyspark", "databricks"), ("redshift", "bigquery"), ("snowflake", "databricks"),
            ("teradata", "snowflake"), ("trino", "spark"), ("tsql", "databricks"), ("tsql", "postgres"), ("cobol", "oracle")}
LIVE = {"postgres", "mysql", "trino", "spark", "duckdb", "sqlite"}
EXPERIMENTAL = {"cobol", "abap"}


def covered(src, dst):
    """Does this route have rules tested end to end? Without them nothing is called clean."""
    if src in EXPERIMENTAL or dst in EXPERIMENTAL:
        return False
    a, b = ("spark" if x == PYSPARK else fam(x) for x in (src, dst))
    live = {fam(x) for x in LIVE}
    return a == b or (a in live and b in live) or any((fam(x), fam(y)) == (a, b) for x, y in FIXTURES)


def outputs_for(target, source=None):
    if target == "abap":
        return ["cds", "abap", "assessment"]
    if target == PYSPARK:
        return ["dataframe", "dataframe_glue", "pyspark", "sql", "parity", "assessment"]
    if source == "cobol":
        return ["cobol", "sql", "assessment", "parity"]
    out = ["sql", "dbt"]
    if FAMILY.get(target) == "spark":
        out = ["glue", "pyspark", "databricks"] + out if target != "hive" else ["glue", "pyspark"] + out
    if target == "athena":
        out = ["athena_deploy"] + out
    return out + ["parity", "assessment"]


# engines whose default LIKE ignores case
CASE_INSENSITIVE = {"sqlite", "mysql", "tsql"}
# engines whose default text collation ignores case in =, GROUP BY and DISTINCT too
CI_COLLATION = {"mysql", "tsql"}
BINARY_DISTINCT = {"mysql": "BINARY", "tsql": "VARBINARY(8000)"}
# engines that ROUND a computed value as a binary double (5.295 -> 5.29); the rest round the decimal (5.30)
ROUND_BINARY = {"duckdb", "sqlite"}
# what DECIMAL / NUMERIC with no precision means in each engine (None = no limit)
DECIMAL_DEFAULT = {"mysql": (10, 0), "spark": (10, 0), "databricks": (10, 0), "hive": (10, 0), "clickhouse": (10, 0),
                   "trino": (38, 0), "presto": (38, 0), "athena": (38, 0), "snowflake": (38, 0), "bigquery": (38, 9),
                   "tsql": (18, 0), "redshift": (18, 0), "duckdb": (18, 3), "teradata": (5, 0),
                   "postgres": None, "oracle": None}


def fam(d):
    return FAMILY.get(d, d)


# Spark 3.3+ built-in functions that sqlglot does not model as typed expressions, so they come
# back as "anonymous" calls. Anything anonymous and not in this list is reported as unknown.
SPARK_BUILTINS = set(
    """
abs acos acosh add_months aes_decrypt aes_encrypt aggregate and any any_value approx_count_distinct
approx_percentile array array_agg array_append array_compact array_contains array_distinct array_except
array_insert array_intersect array_join array_max array_min array_position array_prepend array_remove
array_repeat array_size array_sort array_union arrays_overlap arrays_zip ascii asin asinh assert_true atan
atan2 atanh avg base64 between bigint bin binary bit_and bit_count bit_get bit_length bit_or bit_xor
bitmap_bit_position bitmap_bucket_number bitmap_construct_agg bitmap_count bitmap_or_agg bool_and bool_or
boolean bround btrim cardinality case cast cbrt ceil ceiling char char_length character_length chr coalesce
collect_list collect_set concat concat_ws contains conv convert_timezone corr cos cosh cot count count_if
count_min_sketch covar_pop covar_samp crc32 csc cume_dist curdate current_catalog current_database
current_date current_schema current_timestamp current_timezone current_user date date_add date_diff
date_format date_from_unix_date date_part date_sub date_trunc dateadd datediff datepart day dayofmonth
dayofweek dayofyear decimal decode degrees dense_rank div double e element_at elt encode endswith
equal_null every exists exp explode explode_outer expm1 extract factorial filter find_in_set first
first_value flatten float floor forall format_number format_string from_csv from_json from_unixtime
from_utc_timestamp get get_json_object getbit greatest grouping grouping_id hash hex histogram_numeric
hll_sketch_agg hll_sketch_estimate hll_union hll_union_agg hour hypot if ifnull ilike in initcap inline
inline_outer input_file_block_length input_file_block_start input_file_name instr int isnan isnotnull
isnull java_method json_array_length json_object_keys json_tuple kurtosis lag last last_day last_value
lcase lead least left len length levenshtein like ln localtimestamp locate log log10 log1p log2 lower lpad
ltrim luhn_check make_date make_dt_interval make_interval make_timestamp make_timestamp_ltz
make_timestamp_ntz make_ym_interval map map_concat map_contains_key map_entries map_filter
map_from_arrays map_from_entries map_keys map_values map_zip_with mask max max_by md5 mean median min
min_by minute mod mode monotonically_increasing_id month months_between named_struct nanvl negative
next_day not now nth_value ntile nullif nvl nvl2 octet_length or overlay parse_url percent_rank
percentile percentile_approx pi pmod posexplode posexplode_outer position positive pow power printf
quarter radians raise_error rand randn random range rank reduce reflect regexp regexp_count
regexp_extract regexp_extract_all regexp_instr regexp_like regexp_replace regexp_substr regr_avgx
regr_avgy regr_count regr_intercept regr_r2 regr_slope regr_sxx regr_sxy regr_syy repeat replace reverse
right rint rlike round row_number rpad rtrim schema_of_csv schema_of_json sec second sentences sequence
sha sha1 sha2 shiftleft shiftright shiftrightunsigned shuffle sign signum sin sinh size skewness slice
smallint some sort_array soundex space spark_partition_id split split_part sqrt stack startswith std
stddev stddev_pop stddev_samp str_to_map string struct substr substring substring_index sum tan tanh
timestamp timestamp_micros timestamp_millis timestamp_seconds timestampadd timestampdiff tinyint to_binary
to_char to_csv to_date to_json to_number to_timestamp to_timestamp_ltz to_timestamp_ntz to_unix_timestamp
to_utc_timestamp to_varchar transform transform_keys transform_values translate trim trunc try_add
try_aes_decrypt try_avg try_divide try_element_at try_multiply try_subtract try_sum try_to_binary
try_to_number try_to_timestamp typeof ucase unbase64 unhex unix_date unix_micros unix_millis unix_seconds
unix_timestamp upper url_decode url_encode user uuid var_pop var_samp variance version weekday weekofyear
when width_bucket window window_time xpath xpath_boolean xpath_double xpath_float xpath_int xpath_long
xpath_number xpath_short xpath_string xxhash64 year zip_with
""".split()
)


# Functions with no Spark built-in of the same name, and what to use instead.
UNKNOWN_HINTS = {
    "histogram": "map_from_entries over a GROUP BY count, or a groupBy().count() step",
    "checksum": "no equivalent; for a table fingerprint use sum(xxhash64(col)) or sha2(concat_ws(...), 256)",
    "approx_set": "hll_sketch_agg(x) (Spark 3.5+)",
    "merge": "hll_union_agg(sketch) (Spark 3.5+)",
    "to_iso8601": "date_format(x, \"yyyy-MM-dd'T'HH:mm:ss.SSSXXX\")",
    "normalize": "no built-in; use a Python UDF with unicodedata.normalize",
    "word_stem": "no built-in; use a UDF",
    "json_size": "json_array_length(j) for arrays, or size(from_json(...))",
    "to_utf8": "encode(s, 'UTF-8')",
    "from_utf8": "decode(b, 'UTF-8')",
    "url_extract_port": "cast(regexp_extract(parse_url(u, 'AUTHORITY'), ':(\\\\d+)$', 1) as int)",
    "st_point": "no built-in geospatial functions in Spark; use Apache Sedona",
    "st_contains": "no built-in geospatial functions in Spark; use Apache Sedona",
    "st_distance": "no built-in geospatial functions in Spark; use Apache Sedona",
    "st_geometryfromtext": "no built-in geospatial functions in Spark; use Apache Sedona",
}
URL_PART = {"url_extract_host": "HOST", "url_extract_path": "PATH", "url_extract_protocol": "PROTOCOL",
            "url_extract_query": "QUERY", "url_extract_fragment": "REF"}

T = {
    # code: (level, english, portuguese). {src} and {dst} are engine names.
    "invalid_syntax": ("error", "{dst} would refuse this converted statement; it does not read back as {dst} SQL: {detail}",
                       "{dst} recusaria este comando convertido; ele não pode ser relido como SQL de {dst}: {detail}"),
    "missing_construct": ("error", "The result still uses {what}, which {dst} does not have. Rewrite this part by hand.",
                          "O resultado ainda usa {what}, que o {dst} não tem. Reescreva essa parte à mão."),
    "missing_function": ("error", "{name}() does not exist in {dst}, so the converted statement fails there. Rewrite that expression.",
                         "{name}() não existe em {dst}, então o comando convertido falha lá. Reescreva essa expressão."),
    "group_by_missing": ("error", "{cols}: selected but not in GROUP BY and not inside an aggregate. {src} can accept that, {dst} refuses it. "
                         "Add the column to GROUP BY or pick a value with MAX().",
                         "{cols}: está no SELECT mas não no GROUP BY nem dentro de uma agregação. {src} pode aceitar, {dst} recusa. "
                         "Ponha a coluna no GROUP BY ou escolha um valor com MAX()."),
    "engine_refused": ("error", "{engine} refused the converted statement when it was prepared against empty tables: {detail}",
                       "{engine} recusou o comando convertido ao prepará-lo com tabelas vazias: {detail}"),
    "route_unverified": ("info", "{src} to {dst}: this route has no rules tested end to end yet. What converts without a finding is marked "
                         "\"not verified\", never \"clean\": check it before you rely on it.",
                         "{src} para {dst}: esta rota ainda não tem regras testadas de ponta a ponta. O que converte sem achado sai como "
                         "\"não verificado\", nunca como \"limpo\": confira antes de confiar."),
    "procedural": ("error", "Procedural code ({what}, {lines} lines): rules do not convert procedure bodies. It is kept as it was; rewrite it for {dst} or use the AI review, which converts procedures too.",
                   "Código procedural ({what}, {lines} linhas): as regras não convertem o corpo de procedures. Ficou como estava; reescreva para {dst} ou use a revisão com IA, que também converte procedures."),
    "not_portable": ("warning", "{src}-only statement kept as it is: {what}. {dst} will not run it; remove it or find the {dst} equivalent.",
                     "Comando que só existe no {src}, mantido como está: {what}. O {dst} não roda isso; tire ou ache o equivalente no {dst}."),
    "bteq": ("info", "BTEQ commands ignored (they are not SQL): {cmds}. Error handling such as .IF ERRORCODE has to move to your scheduler or job.",
             "Comandos BTEQ ignorados (não são SQL): {cmds}. O tratamento de erro como .IF ERRORCODE precisa ir para o agendador ou para o job."),
    "td_date_int": ("warning", "Date ± number {expr}: Teradata adds days. Check that {dst} does the same; some engines need DATEADD or INTERVAL.",
                    "Data ± número {expr}: o Teradata soma dias. Confira se o {dst} faz o mesmo; alguns motores precisam de DATEADD ou INTERVAL."),
    "db2_isolation": ("warning", "Isolation clause WITH {lvl} removed: {dst} uses its own isolation. WITH UR read uncommitted rows in Db2; results can differ under load.",
                      "Cláusula de isolamento WITH {lvl} removida: o {dst} usa o próprio isolamento. WITH UR lia linhas não confirmadas no Db2; o resultado pode mudar com carga."),
    "db2_dummy": ("fixed", "FROM SYSIBM.SYSDUMMY1 removed: a SELECT without FROM does the same here.",
                  "FROM SYSIBM.SYSDUMMY1 removido: aqui um SELECT sem FROM faz o mesmo."),
    "db2_duration": ("fixed", "Db2 labeled duration ({expr}) rewritten as an INTERVAL.",
                     "Duração rotulada do Db2 ({expr}) reescrita como INTERVAL."),
    "db2_cast_fn": ("fixed", "Db2 cast function {name}(...) rewritten as CAST.", "Função de conversão do Db2 {name}(...) reescrita como CAST."),
    "db2_decimal": ("warning", "DECIMAL({expr}) rewritten as CAST: Db2 truncates the extra decimal places, a CAST on {dst} may round them. Use TRUNC/FLOOR first if the cents matter.",
                    "DECIMAL({expr}) reescrito como CAST: o Db2 corta as casas decimais a mais, um CAST no {dst} pode arredondar. Use TRUNC/FLOOR antes se os centavos importam."),
    "db2_char": ("warning", "CHAR({expr}) rewritten as CAST to text: Db2 formats dates as ISO (YYYY-MM-DD) and pads decimals; {dst} may use another text format.",
                 "CHAR({expr}) reescrito como CAST para texto: o Db2 formata datas como ISO (AAAA-MM-DD) e completa decimais; o {dst} pode usar outro formato."),
    "db2_days": ("warning", "DAYS() counts days since year 1 in Db2 and has no direct equivalent; DAYS(a) - DAYS(b) is a date difference in days (DATEDIFF).",
                 "DAYS() conta dias desde o ano 1 no Db2 e não tem equivalente direto; DAYS(a) - DAYS(b) é uma diferença de datas em dias (DATEDIFF)."),
    "cobol_host_vars": ("info", "Host variables kept as they are: {vars}.", "Variáveis de host mantidas como estão: {vars}."),
    "cobol_into": ("info", "SELECT ... INTO {vars}: converted without INTO and put back in the program. Db2 returns SQLCODE -811 when more than one row comes back; check what {dst} does.",
                   "SELECT ... INTO {vars}: convertido sem o INTO e recolocado no programa. O Db2 devolve SQLCODE -811 quando volta mais de uma linha; confira o que o {dst} faz."),
    "cobol_cursor_clause": ("info", "Cursor clause kept: {clause}.", "Cláusula do cursor mantida: {clause}."),
    "cobol_blocks": ("info", "{n} EXEC SQL block(s) found: {sql} converted, {ctl} control statement(s) kept as they are ({kinds}).",
                     "{n} bloco(s) EXEC SQL encontrados: {sql} convertidos, {ctl} comando(s) de controle mantidos ({kinds})."),
    "cobol_sqlcode": ("warning", "The program tests SQLCODE {codes}. Error codes differ outside Db2{extra}: review each test.",
                      "O programa testa SQLCODE {codes}. Os códigos de erro mudam fora do Db2{extra_pt}: revise cada teste."),
    "cobol_precompiler": ("info", "Embedded SQL needs a precompiler for {dst}: {how}", "O SQL embutido precisa de um pré-compilador para {dst}: {how_pt}"),
    "cobol_none": ("error", "No EXEC SQL ... END-EXEC blocks found in this program.", "Nenhum bloco EXEC SQL ... END-EXEC encontrado neste programa."),
    "parse_error": ("error", "Could not read this statement as {src} SQL: {detail}",
                    "Não foi possível ler este comando como SQL de {src}: {detail}"),
    "decimal_default": ("fixed", "{expr}: DECIMAL with no precision is DECIMAL{a} in {src} and DECIMAL{b} in {dst}. Written as DECIMAL{a} to keep the digits.",
                        "{expr}: DECIMAL sem precisão é DECIMAL{a} em {src} e DECIMAL{b} em {dst}. Escrito como DECIMAL{a} para manter os dígitos."),
    "decimal_unbounded": ("warning", "{expr}: DECIMAL with no precision has no digit limit in {src}, but means DECIMAL{b} in {dst} (it would round to {s} decimals). "
                          "Written as DECIMAL(38, 10): adjust if your values need more.",
                          "{expr}: DECIMAL sem precisão não tem limite em {src}, mas em {dst} vira DECIMAL{b} (arredondaria para {s} casas). "
                          "Escrito como DECIMAL(38, 10): ajuste se seus valores precisarem de mais."),
    "mysql_div_scale": ("warning", "Division {expr}: MySQL keeps only 4 extra decimals in a division (div_precision_increment), the other engine keeps all of them. Results differ after the 4th decimal; ROUND both sides if that matters.",
                        "Divisão {expr}: o MySQL guarda só 4 casas a mais numa divisão (div_precision_increment), o outro banco guarda todas. O resultado muda depois da 4ª casa; use ROUND se isso importar."),
    "sum_div": ("warning", "Division {expr}: in PostgreSQL, SUM of a BIGINT column is NUMERIC (keeps decimals when divided); in {other} it stays an integer and the division truncates. CAST one side to DECIMAL if you want decimals.",
                "Divisão {expr}: no PostgreSQL, SUM de coluna BIGINT é NUMERIC (a divisão mantém decimais); em {other} continua inteiro e a divisão trunca. Faça CAST de um lado para DECIMAL se quiser decimais."),
    "substr_zero": ("fixed", "{expr}: {src} reads start position 0 as 1; {dst} counts from 1 and would return one character less. Rewritten to start at 1.",
                    "{expr}: {src} lê a posição inicial 0 como 1; {dst} conta a partir de 1 e devolveria um caractere a menos. Reescrito para começar em 1."),
    "tsql_datediff_day": ("fixed", "{expr}: SQL Server counts the midnights crossed (23:59 to 00:01 is 1 day); {dst} would count elapsed time (0). Both dates are cast to DATE to keep SQL Server's count.",
                          "{expr}: o SQL Server conta as meias-noites atravessadas (23:59 até 00:01 dá 1 dia); {dst} contaria o tempo decorrido (0). As duas datas viraram DATE para manter a contagem do SQL Server."),
    "tsql_datediff": ("warning", "{expr}: SQL Server counts the {unit} boundaries crossed (31 Jan to 1 Feb is 1 month); {dst} counts whole {unit}s elapsed (0). Check the values near the edges.",
                      "{expr}: o SQL Server conta as viradas de {unit} atravessadas (31/jan até 1/fev dá 1 mês); {dst} conta {unit}s inteiros decorridos (0). Confira os valores perto das viradas."),
    "tsql_len": ("fixed", "{expr}: SQL Server's LEN ignores trailing spaces, {dst}'s LENGTH counts them. Rewritten as LENGTH(RTRIM(...)).",
                 "{expr}: o LEN do SQL Server ignora espaços no fim, o LENGTH de {dst} conta. Reescrito como LENGTH(RTRIM(...))."),
    "tsql_plus_concat": ("fixed", "{expr}: + joins text in SQL Server; in {dst} it is arithmetic and fails on text. Rewritten as ||.",
                         "{expr}: + junta texto no SQL Server; em {dst} é conta e falha com texto. Reescrito como ||."),
    "oracle_empty": ("warning", "'' is NULL in Oracle: a comparison with '' is never true and '' stored becomes NULL. In {dst} it is an empty string, so {expr} can match rows Oracle never matched.",
                     "'' é NULL no Oracle: comparar com '' nunca é verdadeiro e '' gravado vira NULL. Em {dst} é texto vazio, então {expr} pode trazer linhas que o Oracle nunca trazia."),
    "oracle_concat_null": ("fixed", "{expr}: Oracle's || skips NULLs ('a' || NULL = 'a'); in {dst} the whole result would be NULL. Each side is wrapped in COALESCE(..., '').",
                           "{expr}: o || do Oracle ignora NULL ('a' || NULL = 'a'); em {dst} o resultado inteiro viraria NULL. Cada lado ganhou COALESCE(..., '')."),
    "ddl_type": ("fixed", "{col}: {old} has no exact match in {dst}. Written as {new}.",
                 "{col}: {old} não tem equivalente exato em {dst}. Escrito como {new}."),
    "ddl_type_warn": ("warning", "{col}: {old} became {new} in {dst}. {why}",
                      "{col}: {old} virou {new} em {dst}. {why_pt}"),
    "ddl_oracle_date": ("fixed", "{col}: Oracle's DATE also keeps the time of day. Written as {new} so the hours are not lost.",
                        "{col}: o DATE do Oracle também guarda a hora. Escrito como {new} para não perder as horas."),
    "ddl_identity": ("fixed", "{col}: the auto-numbered column was written with {dst}'s own syntax.",
                     "{col}: a coluna numerada automaticamente foi escrita com a sintaxe de {dst}."),
    "ddl_identity_none": ("warning", "{col}: {dst} has no auto-numbered columns. The numbering was removed: fill the column on load (for example with ROW_NUMBER() or a UUID).",
                          "{col}: {dst} não tem coluna numerada automaticamente. A numeração foi retirada: preencha a coluna na carga (por exemplo com ROW_NUMBER() ou um UUID)."),
    "ddl_keys_dropped": ("warning", "Primary, foreign and unique keys and CHECK rules were removed: {dst} does not accept them in CREATE TABLE. Check duplicates and orphan rows in the load instead.",
                         "Chaves primárias, estrangeiras e únicas e regras CHECK foram retiradas: {dst} não as aceita no CREATE TABLE. Confira duplicados e linhas órfãs na carga."),
    "ddl_keys_info": ("info", "{dst} keeps primary and foreign keys as information only: it does not stop duplicates or orphan rows.",
                      "{dst} guarda chaves primárias e estrangeiras só como informação: não impede duplicados nem linhas órfãs."),
    "ddl_properties": ("warning", "Storage options from {src} were removed ({what}). Set the format, location and partitioning again for {dst}.",
                       "Opções de armazenamento de {src} foram retiradas ({what}). Defina de novo formato, local e partição para {dst}."),
    "ddl_partition_cols": ("fixed", "Partition columns {cols} are declared apart in {src}; they were added back as normal columns.",
                           "As colunas de partição {cols} são declaradas à parte em {src}; voltaram como colunas normais."),
    "ddl_clickhouse_engine": ("fixed", "ClickHouse needs a table engine: added ENGINE = MergeTree ORDER BY {order}.",
                              "O ClickHouse exige um motor de tabela: acrescentado ENGINE = MergeTree ORDER BY {order}."),
    "oracle_outer_join": ("fixed", "{expr}: Oracle's (+) outer join was rewritten as LEFT JOIN. Without it, {dst} would drop the rows that have no match.",
                          "{expr}: o outer join (+) do Oracle virou LEFT JOIN. Sem isso, {dst} perderia as linhas sem correspondência."),
    "instr_occurrence": ("warning", "{expr}: Oracle's INSTR with an occurrence or a negative start position has no direct equivalent in {dst}; the conversion finds the first match from the left. Rewrite it by hand (for example with REGEXP_INSTR).",
                         "{expr}: o INSTR do Oracle com ocorrência ou posição inicial negativa não tem equivalente direto em {dst}; a conversão acha a primeira ocorrência a partir da esquerda. Reescreva à mão (por exemplo com REGEXP_INSTR)."),
    "substr_negative": ("fixed", "{expr}: a negative start counts from the end in {src}; {dst} would return the whole text or nothing. Rewritten with RIGHT().",
                        "{expr}: posição inicial negativa conta a partir do fim em {src}; {dst} devolveria o texto inteiro ou nada. Reescrito com RIGHT()."),
    "substr_negative_expr": ("warning", "{expr}: a negative start counts from the end in {src}, but not in {dst}. If the start can be negative, rewrite it with RIGHT().",
                             "{expr}: posição inicial negativa conta a partir do fim em {src}, mas não em {dst}. Se a posição puder ser negativa, reescreva com RIGHT()."),
    "tsql_float": ("fixed", "{expr}: FLOAT is an 8-byte number in SQL Server; in {dst} it would become a 4-byte REAL and lose digits. Written as DOUBLE.",
                   "{expr}: FLOAT é um número de 8 bytes no SQL Server; em {dst} viraria REAL de 4 bytes e perderia dígitos. Escrito como DOUBLE."),
    "tsql_avg_int": ("warning", "{expr}: SQL Server returns AVG of an integer column as an integer (the decimals are cut); {other} keeps the decimals. If the column is an integer, the averages will differ.",
                     "{expr}: o SQL Server devolve AVG de coluna inteira como inteiro (corta os decimais); {other} mantém os decimais. Se a coluna for inteira, as médias vão diferir."),
    "date_plus_int": ("fixed", "{expr}: date + number adds days in {src}; in {dst} it would give a different value or fail. Rewritten as a date addition in days.",
                      "{expr}: data + número soma dias em {src}; em {dst} daria outro valor ou erro. Reescrito como soma de dias."),
    "oracle_empty_target": ("warning", "{expr}: '' is an empty string in {src} but NULL in Oracle. Comparisons with '' are never true there, and '' stored becomes NULL.",
                            "{expr}: '' é texto vazio em {src} mas NULL no Oracle. Lá, comparar com '' nunca é verdadeiro, e '' gravado vira NULL."),
    "rownum_limit": ("fixed", "ROWNUM filter rewritten as LIMIT: {dst} has no ROWNUM.",
                     "Filtro de ROWNUM reescrito como LIMIT: {dst} não tem ROWNUM."),
    "rownum": ("warning", "{expr}: ROWNUM does not exist in {dst}, and with ORDER BY Oracle numbers the rows before sorting. Rewrite it with ROW_NUMBER() OVER (...) or LIMIT.",
               "{expr}: ROWNUM não existe em {dst}, e com ORDER BY o Oracle numera as linhas antes de ordenar. Reescreva com ROW_NUMBER() OVER (...) ou LIMIT."),
    "lateral_view": ("warning", "LATERAL VIEW is Hive and Spark syntax; {dst} does not accept it. Rewrite it with {dst}'s own way to unnest arrays.",
                     "LATERAL VIEW é sintaxe de Hive e Spark; {dst} não aceita. Reescreva com a forma de {dst} de abrir arrays."),
    "insert_partition": ("warning", "INSERT ... PARTITION (...) is Hive and Spark syntax; {dst} does not accept it. Write the partition value as a column and replace the partition with DELETE + INSERT or MERGE.",
                         "INSERT ... PARTITION (...) é sintaxe de Hive e Spark; {dst} não aceita. Grave o valor da partição como coluna e troque a partição com DELETE + INSERT ou MERGE."),
    "oracle_dual": ("fixed", "FROM DUAL removed: {dst} selects constants without a table.",
                    "FROM DUAL removido: {dst} seleciona constantes sem tabela."),
    "dow": ("fixed", "{expr}: day-of-week numbers differ ({src} and {dst} start the week on different days or count from 0 or 1). Rewritten to give {src}'s numbers.",
            "{expr}: os números do dia da semana mudam ({src} e {dst} começam a semana em dias diferentes ou contam a partir de 0 ou 1). Reescrito para dar os números de {src}."),
    "like_case": ("fixed", "LIKE {expr}: {src} ignores upper/lower case here, {dst} does not. Both sides were wrapped in LOWER() to keep {src}'s result.",
                  "LIKE {expr}: {src} ignora maiúsculas e minúsculas, {dst} não. Os dois lados ganharam LOWER() para manter o resultado de {src}."),
    "like_case_warn": ("warning", "LIKE {expr}: {src} tells upper from lower case, {dst} usually does not (it depends on the collation). Check matches that differ only in case.",
                       "LIKE {expr}: {src} diferencia maiúsculas de minúsculas, {dst} em geral não (depende da collation). Confira textos que só mudam na caixa."),
    "collation_eq": ("warning", "Text comparison: {ci}'s default collation ignores case ('Active' = 'active'), {cs} does not. Equality, IN, GROUP BY, DISTINCT and PARTITION BY on text can give different rows.",
                     "Comparação de texto: a collation padrão de {ci} ignora maiúsculas ('Active' = 'active'), {cs} não. Igualdade, IN, GROUP BY, DISTINCT e PARTITION BY em texto podem dar linhas diferentes."),
    "round_float": ("warning", "ROUND({expr}): {src} and {dst} round a computed decimal value differently at the last digit (5.295 can become 5.29 or 5.30). "
                    "CAST the value to DECIMAL before ROUND if the digits must match.",
                    "ROUND({expr}): {src} e {dst} arredondam um valor decimal calculado de forma diferente no último dígito (5,295 pode virar 5,29 ou 5,30). "
                    "Faça CAST para DECIMAL antes do ROUND se os dígitos precisam bater."),
    "int_div_literal": ("fixed", "Integer division {expr}: {src} truncates it, {dst} would not. Rewritten to keep the integer result.",
                        "Divisão inteira {expr}: {src} trunca, {dst} não. Reescrita para manter o resultado inteiro."),
    "int_div": ("warning", "Division {expr}: if both sides are integers, {src} truncates (7/2 = 3) but {dst} returns 3.5. "
                "Use integer division on purpose, or CAST one side if you want decimals.",
                "Divisão {expr}: se os dois lados forem inteiros, {src} trunca (7/2 = 3) e {dst} devolve 3,5. "
                "Use divisão inteira de propósito, ou CAST num dos lados se quiser decimais."),
    "div_to_typed": ("fixed", "Division: {src} returns decimals and {dst} truncates integers. One side was cast so the result stays the same.",
                     "Divisão: {src} devolve decimais e {dst} trunca inteiros. Um dos lados ganhou CAST para o resultado continuar igual."),
    "nulls_order": ("fixed", "ORDER BY: {src} and {dst} sort NULLs differently by default. Added NULLS FIRST / NULLS LAST to keep {src}'s order.",
                    "ORDER BY: {src} e {dst} ordenam NULL de forma diferente. Acrescentado NULLS FIRST / NULLS LAST para manter a ordem de {src}."),
    "array_agg_order": ("fixed", "Ordered array aggregation: {dst}'s collect_list has no order. Rewritten to sort a list of structs so the order is kept.",
                        "Agregação de array ordenada: o collect_list de {dst} não tem ordem. Reescrita ordenando uma lista de structs para manter a ordem."),
    "array_agg_order_multi": ("warning", "Ordered array aggregation with several sort keys: {dst}'s collect_list has no order. Sort the input first or use array_sort with a comparator.",
                              "Agregação de array ordenada com várias chaves: o collect_list de {dst} não tem ordem. Ordene antes ou use array_sort com comparador."),
    "catalog_prefix": ("fixed", "Removed the Athena catalog prefix from {name}.", "Retirado o prefixo de catálogo do Athena em {name}."),
    "unknown_function": ("warning", "{name}() is not a built-in function in {dst}. {hint}", "{name}() não existe em {dst}. {hint}"),
    "passthrough_function": ("warning", "{name}() was copied as is: the converter does not know it in {src}. Confirm it exists in {dst}, or create a UDF.",
                             "{name}() foi copiada como está: o conversor não a conhece em {src}. Confirme que existe em {dst}, ou crie uma UDF."),
    "rewritten_function": ("fixed", "{name}() has no {dst} equivalent by that name. Rewritten as {target}.",
                           "{name}() não existe em {dst} com esse nome. Reescrita como {target}."),
    "unsupported": ("warning", "The converter could not fully translate this to {dst}: {detail}. Check that part by hand.",
                    "O conversor não conseguiu traduzir tudo para {dst}: {detail}. Confira esse trecho à mão."),
    "cast_strict_to_lenient": ("info", "CAST: a value that cannot be converted fails the query in {src}, but becomes NULL in {dst} with default settings. "
                               "Rows that would have failed pass silently. Compare row counts and NULL counts after the first run.",
                               "CAST: um valor que não converte derruba a consulta em {src}, mas vira NULL em {dst} na configuração padrão. "
                               "Linhas que dariam erro passam em silêncio. Compare contagens de linhas e de NULL depois da primeira execução."),
    "cast_lenient_to_strict": ("fixed", "CAST: a value that cannot be converted gives NULL in {src} but fails the whole query in {dst}. "
                               "CAST became TRY_CAST (SAFE_CAST in BigQuery) to keep {src}'s behaviour; switch back where you want bad data to fail.",
                               "CAST: um valor que não converte vira NULL em {src}, mas derruba a consulta inteira em {dst}. "
                               "O CAST virou TRY_CAST (SAFE_CAST no BigQuery) para manter o comportamento de {src}; volte onde quiser que dado ruim dê erro."),
    "array_index": ("fixed", "Array subscript: arrays start at {a} in {src} and at {b} in {dst}. Indexes were shifted.",
                    "Índice de array: começa em {a} em {src} e em {b} em {dst}. Os índices foram ajustados."),
    "map_subscript": ("info", "Map lookup m[key]: a missing key fails in {src} and returns NULL in {dst}.",
                      "Busca em map m[chave]: chave ausente dá erro em {src} e devolve NULL em {dst}."),
    "ordinality": ("warning", "UNNEST ... WITH ORDINALITY became posexplode: the position {col} is 1-based in {src} and 0-based in {dst}. Use {col} + 1 where the value matters.",
                   "UNNEST ... WITH ORDINALITY virou posexplode: a posição {col} começa em 1 em {src} e em 0 em {dst}. Use {col} + 1 onde o valor importa."),
    "explode_emulated": ("info", "explode/posexplode has no direct {dst} equivalent; it was rewritten with UNNEST. Check NULL and empty arrays, which explode_outer keeps.",
                         "explode/posexplode não existe em {dst}; foi reescrito com UNNEST. Confira arrays nulos e vazios, que o explode_outer mantém."),
    "regexp_group": ("fixed", "regexp_extract without a group: {src} returns the whole match, {dst} returns group 1 by default. Group 0 was made explicit.",
                     "regexp_extract sem grupo: {src} devolve o trecho inteiro, {dst} devolve o grupo 1 por padrão. O grupo 0 foi explicitado."),
    "datetime_pattern": ("info", "Date pattern converted from {src} to {dst}: {before} became {after}. Check it against a few real values.",
                         "Formato de data convertido de {src} para {dst}: {before} virou {after}. Confira com alguns valores reais."),
    "json_extract": ("warning", "JSON extraction: for string values {src} returns JSON with quotes (\"abc\") and {dst} returns the bare text (abc).",
                     "Extração de JSON: para textos {src} devolve JSON com aspas (\"abc\") e {dst} devolve o texto puro (abc)."),
    "json_scalar": ("warning", "get_json_object became JSON_EXTRACT_SCALAR: for objects and arrays {src} returns the JSON text but {dst} returns NULL. Use JSON_EXTRACT there.",
                    "get_json_object virou JSON_EXTRACT_SCALAR: para objetos e arrays {src} devolve o texto JSON, mas {dst} devolve NULL. Use JSON_EXTRACT nesses casos."),
    "cast_json": ("warning", "CAST(... AS JSON) became to_json(): {dst}'s to_json only accepts structs, maps and arrays.",
                  "CAST(... AS JSON) virou to_json(): o to_json de {dst} só aceita struct, map e array."),
    "timezone": ("info", "Time zones: {src} and {dst} handle time-zone-aware timestamps differently. Check the converted expressions and the session time zone.",
                 "Fuso horário: {src} e {dst} tratam timestamps com fuso de formas diferentes. Confira as expressões convertidas e o fuso da sessão."),
    "approx": ("info", "{name}: approximate functions use different algorithms in {dst}, so results can differ slightly.",
               "{name}: funções aproximadas usam algoritmos diferentes em {dst}, então o resultado pode variar um pouco."),
    "datediff_version": ("info", "DATEDIFF(unit, start, end) needs Spark 3.3 or newer (AWS Glue 4.0+).",
                         "DATEDIFF(unidade, início, fim) precisa do Spark 3.3 ou mais novo (AWS Glue 4.0+)."),
    "tablesample": ("info", "TABLESAMPLE returns a different random sample in {dst}.", "TABLESAMPLE devolve outra amostra aleatória em {dst}."),
    "df_sql_kept": ("info", "PySpark: kept as spark.sql(...) in the DataFrame script ({why}). It runs as it is; rewrite it with DataFrame calls only if your team needs that.",
                    "PySpark: mantido como spark.sql(...) no script de DataFrame ({why}). Roda como está; reescreva com chamadas de DataFrame só se o time precisar."),
    "df_dml": ("info", "PySpark: {what} stays as spark.sql(...); on Spark it needs a Delta Lake or Iceberg table.",
               "PySpark: {what} fica como spark.sql(...); no Spark precisa de tabela Delta Lake ou Iceberg."),
    "not_a_view": ("info", "Not a CREATE VIEW: converted as a query named {name}.", "Não é um CREATE VIEW: convertido como a consulta {name}."),
    "ctas": ("warning", "CREATE TABLE AS with {src} table properties: the properties (format, location, partitioning) were dropped. Set them again for {dst}.",
             "CREATE TABLE AS com propriedades de tabela de {src}: as propriedades (formato, local, partição) foram retiradas. Defina de novo para {dst}."),
    "cycle": ("error", "Views depend on each other in a cycle: {names}. They cannot be built in order.",
              "As views dependem umas das outras em ciclo: {names}. Não dá para montá-las em ordem."),
    "dup_view": ("warning", "{name} is defined more than once; the last definition wins.", "{name} aparece mais de uma vez; vale a última definição."),
    "py_fstring": ("info", "This SQL is built with an f-string: {vars} were kept as placeholders (__name__) and put back in the output.",
                   "Este SQL é montado com f-string: {vars} ficaram como marcadores (__nome__) e voltam no resultado."),
    "py_dataframe": ("warning", "The script also transforms data with the DataFrame API ({calls}). Those steps are code, not SQL, so they are not converted here. Use the AI conversion below for them.",
                     "O script também transforma dados com a API de DataFrame ({calls}). Esses passos são código, não SQL, então não são convertidos aqui. Use a conversão com IA abaixo para eles."),
    "py_nosql": ("error", "No spark.sql(\"...\") calls with SQL text were found in this script.",
                 "Nenhuma chamada spark.sql(\"...\") com texto SQL foi encontrada neste script."),
    "py_syntax": ("error", "This is not valid Python: {detail}", "Isto não é Python válido: {detail}"),
    "py_catalog": ("info", "The script reads from the Glue Data Catalog: {tables}. Those become plain table references.",
                   "O script lê do Glue Data Catalog: {tables}. Elas viram referências comuns de tabela."),
}


class Ctx:
    def __init__(self, src, dst):
        self.origin, self.target = src, dst  # what the user picked (db2 / cobol / pyspark stay visible here)
        src = PARSE_AS.get(src, src)
        self.src, self.dst = src, dst
        self.sname, self.dname = LEGACY.get(self.origin) or DIALECTS.get(src, src), DIALECTS.get(dst, dst)
        self.S, self.D = Dialect.get_or_raise(src), Dialect.get_or_raise(dst)
        self.cross = self.origin in LEGACY or fam(src) != fam(dst)
        self.legacy = self.origin in LEGACY

    def f(self, code, **kw):
        level, en, pt = T[code]
        kw.setdefault("src", self.sname)
        kw.setdefault("dst", self.dname)
        return {"level": level, "code": code, "en": en.format(**kw), "pt": pt.format(**kw)}


def _short(node, dialect, limit=60):
    try:
        s = node.sql(dialect)
    except Exception:  # pragma: no cover
        s = str(node)
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ---------------------------------------------------------------- splitting

PROC_START = re.compile(r"^\s*(CREATE\s+(OR\s+(REPLACE|ALTER)\s+)?(EDITIONABLE\s+|NONEDITIONABLE\s+)?"
                        r"(PROCEDURE|PROC|FUNCTION|TRIGGER|PACKAGE(\s+BODY)?|MACRO|TYPE\s+BODY)\b|BEGIN\b|DECLARE\b(?!\s+\w+\s+CURSOR))", re.I)
_OPEN = re.compile(r"\b(BEGIN|CASE)\b", re.I)
_CLOSE = re.compile(r"\bEND\b(?!\s*(IF|LOOP|WHILE|REPEAT|FOR|CASE)\b)", re.I)
_SEP_LINE = re.compile(r"^[ \t]*(GO|/)[ \t]*$", re.I | re.M)


def _strip_comments(t):
    return re.sub(r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'", " ", t, flags=re.S)


def split_statements(text, dialect):
    """Split on top-level semicolons with sqlglot's tokenizer, so semicolons inside strings and
    comments are safe. Lines with only GO (SQL Server) or / (Oracle) also end a statement, and a
    procedure, function, trigger or anonymous block is kept whole: its inner semicolons do not split
    it. Returns a list of (start_line, statement_text)."""
    seps = set()

    def sep(m):
        seps.add(m.start())
        return ";" + " " * (len(m.group(0)) - 1)
    text = _SEP_LINE.sub(sep, text)
    # PostgreSQL / Snowflake dollar-quoted bodies: hide their semicolons from the splitter
    masked = re.sub(r"(\$\w*\$)(.*?)\1", lambda m: m.group(1) + m.group(2).replace(";", " ") + m.group(1), text, flags=re.S)
    try:
        tokens = Tokenizer(dialect=dialect).tokenize(masked)
    except TokenError:
        return [(1, text.strip())] if text.strip() else []
    out, start = [], 0
    for tok in tokens:
        if tok.token_type == TokenType.SEMICOLON:
            out.append((start, tok.start))
            start = tok.end + 1
    out.append((start, len(text)))
    # Glue procedural blocks back together. A block goes on while BEGIN/END are open, through an
    # Oracle declaration section (IS/AS before BEGIN), or, on SQL Server, until the next GO line.
    merged, i = [], 0
    while i < len(out):
        a, b = out[i]
        chunk = text[a:b]
        if PROC_START.match(_strip_comments(chunk).lstrip()):
            j = i
            later_sep = any(p >= b for p in seps)
            while j + 1 < len(out) and out[j][1] not in seps:
                body = _strip_comments(text[a:out[j][1]])
                seen_begin = bool(re.search(r"\bBEGIN\b", body, re.I))
                depth = len(_OPEN.findall(body)) - len(_CLOSE.findall(body))
                if seen_begin and depth > 0:
                    pass
                elif not seen_begin and dialect == "oracle" and re.search(r"\b(IS|AS)\b", body, re.I) and "$$" not in chunk:
                    pass
                elif dialect == "tsql" and later_sep and not (seen_begin and depth <= 0):
                    pass
                else:
                    break
                j += 1
            b = out[j][1]
            i = j + 1
        else:
            i += 1
        merged.append((a, b))
    result = []
    for a, b in merged:
        chunk = text[a:b]
        if chunk.strip() and re.search(r"\w", re.sub(r"--[^\n]*|/\*.*?\*/", "", chunk, flags=re.S)):
            lead = len(chunk) - len(chunk.lstrip())
            result.append((text.count("\n", 0, a + lead) + 1, chunk.strip()))
    return result


# ---------------------------------------------------------------- legacy: Teradata BTEQ, Db2, COBOL

BTEQ_LINE = re.compile(r"^[ \t]*\.(\w+)[^\n]*$", re.M)


def strip_bteq(text):
    """BTEQ scripts mix dot commands (.LOGON, .IF ERRORCODE, .QUIT) with SQL. Blank them out,
    keeping line numbers, and report which ones were there."""
    cmds = {}

    def blank(m):
        cmds[m.group(1).upper()] = cmds.get(m.group(1).upper(), 0) + 1
        return ""
    return BTEQ_LINE.sub(blank, text), cmds


_DB2_DUR = re.compile(r"([+-])\s*(\d+)\s+(YEARS?|MONTHS?|DAYS?|HOURS?|MINUTES?|SECONDS?)\b", re.I)


def _db2_normalize(sql):
    """Db2 syntax that sqlglot does not read, rewritten to standard SQL. Returns (sql, notes)."""
    notes = []
    sql = re.sub(r"\bCURRENT\s+(DATE|TIMESTAMP|TIME)\b", lambda m: "CURRENT_" + m.group(1).upper(), sql, flags=re.I)
    sql = re.sub(r"\bCURRENT\s+(SCHEMA|SQLID|USER)\b", "CURRENT_USER", sql, flags=re.I)
    m = re.search(r"\bWITH\s+(UR|CS|RS|RR)\s*$", sql, re.I)
    if m:
        notes.append(("db2_isolation", {"lvl": m.group(1).upper()}))
        sql = sql[:m.start()].rstrip()
    if re.search(r"\bFROM\s+SYSIBM\.SYSDUMMY1\b", sql, re.I):
        notes.append(("db2_dummy", {}))
        sql = re.sub(r"\s*\bFROM\s+SYSIBM\.SYSDUMMY1\b", "", sql, flags=re.I)
    for m in list(_DB2_DUR.finditer(sql)):
        notes.append(("db2_duration", {"expr": m.group(0).strip()}))
    sql = _DB2_DUR.sub(lambda m: f"{m.group(1)} INTERVAL '{m.group(2)}' {m.group(3).upper().rstrip('S')}", sql)
    sql = re.sub(r"\bVALUE\s*\(", "COALESCE(", sql, flags=re.I)
    sql = re.sub(r"\bOPTIMIZE\s+FOR\s+\d+\s+ROWS?\b", "", sql, flags=re.I)
    return sql, notes


DB2_CASTS = {"decimal": "DECIMAL", "dec": "DECIMAL", "integer": "INT", "int": "INT", "smallint": "SMALLINT",
             "bigint": "BIGINT", "double": "DOUBLE", "char": "VARCHAR(100)", "varchar": "VARCHAR(100)", "digits": "VARCHAR(100)"}

_HOSTVAR = re.compile(r"(?<![\w:]):([A-Za-z][\w-]*(?:\.[A-Za-z][\w-]*)*)(\s*(?:INDICATOR\s*)?:[A-Za-z][\w-]*)?")
_EXEC = re.compile(r"\bEXEC\s+SQL\b(.*?)\bEND-EXEC\b", re.I | re.S)
CONTROL = re.compile(r"^\s*(INCLUDE|BEGIN\s+DECLARE|END\s+DECLARE|WHENEVER|OPEN|CLOSE|FETCH|COMMIT|ROLLBACK|CONNECT|"
                     r"DISCONNECT|SET\s+CONNECTION|PREPARE|EXECUTE|DESCRIBE|SAVEPOINT|RELEASE|LOCK|CALL|GET\s+DIAGNOSTICS)\b", re.I)


def _cobol_lines(code):
    """(line_no, text) for COBOL code lines. Fixed format (sequence area in columns 1-6, indicator in
    column 7) is detected and comment lines are dropped; free format is read as it is."""
    lines = code.split("\n")
    body = [l for l in lines if l.strip()]
    fixed = body and sum(1 for l in body if len(l) > 6 and re.fullmatch(r"[\d ]{6}", l[:6])) >= 0.6 * len(body)
    out = []
    for n, l in enumerate(lines, 1):
        if fixed:
            if len(l) > 6 and l[6] in "*/":
                out.append((n, ""))
                continue
            out.append((n, l[7:72] if len(l) > 7 else ""))
        else:
            out.append((n, "" if l.lstrip().startswith("*>") else l))
    return out, bool(fixed)


def extract_cobol(code):
    """Pull the embedded SQL out of a COBOL program. Returns (statements, notes, blocks):
    statements as (line, name, sql, placeholders) like extract_pyspark, and blocks with what is
    needed to put the converted SQL back into the program."""
    lines, fixed = _cobol_lines(code)
    joined, starts, pos = [], [], 0
    for n, t in lines:
        starts.append((pos, n))
        joined.append(t)
        pos += len(t) + 1
    text = "\n".join(joined)

    def line_at(off):
        lo, hi = 0, len(starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if starts[mid][0] <= off:
                lo = mid
            else:
                hi = mid - 1
        return starts[lo][1]

    stmts, blocks, kinds, hv_all = [], [], {}, []
    for k, m in enumerate(_EXEC.finditer(text), 1):
        raw = " ".join(m.group(1).split())
        first, last = line_at(m.start()), line_at(m.end() - 1)
        tail = text[m.end():].split("\n", 1)[0]
        block = {"first": first, "last": last, "raw": raw, "period": tail.strip().startswith("."), "sql_index": None}
        blocks.append(block)
        if not raw or CONTROL.match(raw):
            kw = (re.match(r"\s*(\w+(?:\s+DECLARE)?)", raw) or [None, "?"])[1].upper()
            kinds[kw] = kinds.get(kw, 0) + 1
            continue
        sql, name, prefix, suffix, into = raw, f"stmt_{first}", "", "", []
        cur = re.match(r"DECLARE\s+([\w-]+)\s+(?:(?:SENSITIVE|INSENSITIVE|ASENSITIVE|NO\s+SCROLL|SCROLL)\s+)*CURSOR\s+"
                       r"(?:WITH(?:OUT)?\s+(?:HOLD|RETURN)\s+)*FOR\s+(.*)$", sql, re.I | re.S)
        if cur:
            name, prefix, sql = f"cursor {cur.group(1)}", raw[:cur.start(2)], cur.group(2)
            if not re.match(r"\s*(SELECT|WITH|\()", sql, re.I):  # DECLARE c CURSOR FOR stmt_name
                kinds["DECLARE CURSOR"] = kinds.get("DECLARE CURSOR", 0) + 1
                continue
        elif re.match(r"DECLARE\b", sql, re.I):  # DECLARE TABLE / STATEMENT: documentation only
            kinds["DECLARE"] = kinds.get("DECLARE", 0) + 1
            continue
        tc = re.search(r"\s+(FOR\s+(UPDATE(\s+OF\s+[\w\s,.-]+)?|READ\s+ONLY|FETCH\s+ONLY)|WHERE\s+CURRENT\s+OF\s+[\w-]+)\s*$", sql, re.I)
        if tc:
            suffix, sql = " " + tc.group(1).strip(), sql[:tc.start()]
        mi = re.match(r"(SELECT\b.*?)\bINTO\s+(.*?)\s+(FROM\b.*)$", sql, re.I | re.S)
        if mi and re.match(r"\s*:", mi.group(2)):
            into, sql = [v.strip() for v in mi.group(2).split(",")], mi.group(1) + mi.group(3)
            name = f"select into, line {first}" if name.startswith("stmt_") else name
        ph = []

        def hv(mm, ph=ph):
            key = f"__hv{len(ph) + 1}__"
            ph.append((key, mm.group(0).strip()))
            return key
        sql = _HOSTVAR.sub(hv, sql)
        hv_all += [p[1] for p in ph] + into
        block.update(sql_index=len(stmts), prefix=prefix, suffix=suffix, into=into)
        stmts.append((first, name, sql.strip(), ph))
    notes = []
    if not blocks:
        notes.append(("cobol_none", {}))
    else:
        notes.append(("cobol_blocks", {"n": len(blocks), "sql": len(stmts), "ctl": sum(kinds.values()),
                                       "kinds": ", ".join(f"{k} ×{v}" for k, v in sorted(kinds.items())) or "-"}))
    codes = sorted(set(re.findall(r"SQLCODE\s*(?:NOT\s*)?(?:=|<|>|EQUAL(?:\s+TO)?|<>)\s*([+-]?\d+)", text, re.I)), key=lambda x: int(x))
    if codes:
        notes.append(("cobol_sqlcode", {"codes": ", ".join(codes)}))
    return stmts, notes, {"blocks": blocks, "fixed": fixed}


PRECOMPILER = {
    "oracle": ("Oracle Pro*COBOL. Note: without MODE=ANSI, Pro*COBOL returns SQLCODE +1403 for no rows, not +100.",
               "Oracle Pro*COBOL. Atenção: sem MODE=ANSI, o Pro*COBOL devolve SQLCODE +1403 para nenhuma linha, e não +100."),
    "postgres": ("for example the open-source ocesql (GnuCOBOL) or a commercial one such as Micro Focus OpenESQL.",
                 "por exemplo o ocesql, de código aberto (GnuCOBOL), ou um comercial como o Micro Focus OpenESQL."),
    "tsql": ("for example Micro Focus OpenESQL (through ODBC).", "por exemplo o Micro Focus OpenESQL (via ODBC)."),
}
NO_PRECOMPILER = ("{dst} has no COBOL precompiler. These blocks usually become calls to a service or a batch job; use the converted SQL as its specification.",
                  "O {dst} não tem pré-compilador para COBOL. Esses blocos costumam virar chamadas a um serviço ou a um job em lote; use o SQL convertido como especificação.")


def _wrap_sql(sql, width):
    """Split one-line SQL at spaces outside quotes so each piece fits in width."""
    words, cur, q = [], "", False
    for ch in sql:
        if ch == "'":
            q = not q
        if ch == " " and not q:
            words.append(cur)
            cur = ""
        else:
            cur += ch
    words.append(cur)
    lines, line = [], ""
    for w in words:
        if line and len(line) + 1 + len(w) > width:
            lines.append(line)
            line = w
        else:
            line = (line + " " + w) if line else w
    if line:
        lines.append(line)
    return lines


def _top_level_from(sql):
    depth, q = 0, False
    for i, ch in enumerate(sql):
        if ch == "'":
            q = not q
        elif not q:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and sql[i:i + 6].upper() == " FROM ":
                return i
    return -1


def rebuild_cobol(code, meta, items_by_index, c):
    """The original program with each converted EXEC SQL block put back in place (Area B,
    columns 12-72 in fixed format) and a comment line above it."""
    lines = code.split("\n")
    fixed = meta["fixed"]
    out, skip_to = [], 0
    by_first = {b["first"]: b for b in meta["blocks"]}
    pad, width = ("       " + "    ", 72 - 11) if fixed else ("           ", 100)
    for n, l in enumerate(lines, 1):
        if n <= skip_to:
            continue
        b = by_first.get(n)
        it = items_by_index.get(b["sql_index"]) if b and b["sql_index"] is not None else None
        if not b or it is None:
            out.append(l)
            continue
        if it["kind"] == "error":
            out.append(("      *" if fixed else "      *>") + " SHIFTPROOF: could not convert the block below, check it by hand")
            out.append(l)
            continue
        sql = it.get("flat_sql") or " ".join(it["target_sql"].split())
        if b["into"]:
            at = _top_level_from(sql)
            if at > 0:
                sql = sql[:at] + " INTO " + ", ".join(b["into"]) + sql[at:]
        sql = b["prefix"] + sql + b["suffix"]
        head = l[:7] if fixed else ""
        before = l[7:72] if fixed else l
        k = re.search(r"\bEXEC\s+SQL\b", before, re.I)
        lead = before[:k.start()] if k else ""
        if lead.strip():
            out.append(head + lead.rstrip())
        out.append(("      *" if fixed else "      *>") + f" SHIFTPROOF: {c.sname} -> {c.dname}"[:65])
        out.append(pad + "EXEC SQL")
        for piece in _wrap_sql(sql, width - 2):
            out.append(pad + "  " + piece)
        out.append(pad + "END-EXEC" + ("." if b["period"] else ""))
        skip_to = b["last"]
    return "\n".join(out)


# ---------------------------------------------------------------- PySpark / Glue scripts

DF_METHODS = {"select", "selectExpr", "filter", "where", "groupBy", "groupby", "agg", "join", "withColumn",
              "withColumnRenamed", "drop", "dropDuplicates", "distinct", "orderBy", "sort", "union",
              "unionByName", "pivot", "explode", "fillna", "na", "alias", "limit", "crossJoin", "window",
              "withColumns", "toDF", "apply_mapping", "resolveChoice", "relationalize"}


def extract_pyspark(code):
    """Pull the SQL out of a PySpark / Glue script. Returns (statements, notes) where statements is a
    list of (line, name, sql, placeholders) and notes is a list of (code, kwargs)."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [], [("py_syntax", {"detail": f"line {e.lineno}: {e.msg}"})]
    var_of_call, names_by_var, stmts, notes = {}, {}, [], []
    df_calls, catalog = {}, []

    def sql_text(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value, []
        if isinstance(node, ast.JoinedStr):
            parts, ph = [], []
            for v in node.values:
                if isinstance(v, ast.Constant):
                    parts.append(str(v.value))
                elif isinstance(v, ast.FormattedValue):
                    src = ast.unparse(v.value)
                    key = re.sub(r"\W+", "_", src).strip("_") or "value"
                    parts.append(f"__{key}__")
                    ph.append((f"__{key}__", src))
            return "".join(parts), ph
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            a, pa = sql_text(node.left)
            b, pb = sql_text(node.right)
            if a is not None and b is not None:
                return a + b, pa + pb
        return None, []

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    var_of_call[id(node.value)] = tgt.id
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in ("createOrReplaceTempView", "createTempView", "createOrReplaceGlobalTempView", "saveAsTable") \
                    and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.func.value, ast.Name):
                names_by_var.setdefault(node.func.value.id, str(node.args[0].value))
            if attr in DF_METHODS:
                df_calls[attr] = df_calls.get(attr, 0) + 1
            if attr == "from_catalog":
                kw = {k.arg: k.value for k in node.keywords}
                db, tb = kw.get("database"), kw.get("table_name")
                if isinstance(db, ast.Constant) and isinstance(tb, ast.Constant):
                    catalog.append(f"{db.value}.{tb.value}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "sql" and node.args:
            text, ph = sql_text(node.args[0])
            if text is None and isinstance(node.args[0], ast.Name):
                # spark.sql(query) where query = """..."""
                for a in ast.walk(tree):
                    if isinstance(a, ast.Assign) and any(isinstance(t, ast.Name) and t.id == node.args[0].id for t in a.targets):
                        text, ph = sql_text(a.value)
            if text is None or not text.strip():
                continue
            var = var_of_call.get(id(node))
            name = names_by_var.get(var) if var else None
            stmts.append((node.lineno, name or var, text.strip().rstrip(";"), ph))
    stmts.sort(key=lambda s: s[0])
    if df_calls:
        notes.append(("py_dataframe", {"calls": ", ".join(f"{k} ×{v}" for k, v in sorted(df_calls.items(), key=lambda x: -x[1])[:6])}))
    if catalog:
        notes.append(("py_catalog", {"tables": ", ".join(dict.fromkeys(catalog))}))
    if not stmts:
        notes.append(("py_nosql", {}))
    return stmts, notes


# ---------------------------------------------------------------- rewrites

def _table_name(t):
    return ".".join(p.name for p in (t.args.get("catalog"), t.args.get("db"), t.this) if p is not None)


def _sort_structs(value, key, desc):
    struct = exp.Struct(expressions=[
        exp.PropertyEQ(this=exp.to_identifier("k"), expression=key.copy()),
        exp.PropertyEQ(this=exp.to_identifier("v"), expression=value.copy()),
    ])
    sorted_list = exp.Anonymous(this="ARRAY_SORT", expressions=[exp.Anonymous(this="COLLECT_LIST", expressions=[struct])])
    if desc:
        sorted_list = exp.Anonymous(this="REVERSE", expressions=[sorted_list])
    lam = sqlglot.parse_one("TRANSFORM(a, s -> s.v)", read="spark")
    lam.set("this", sorted_list)
    return lam


_SRC_TEXT = {}


ZERO_AS_ONE = {"spark", "databricks", "hive", "oracle"}  # SUBSTR(s, 0, n) starts at 1 there
# SUBSTR(s, -3) counts from the end there; elsewhere a negative start is before the text
NEG_SUBSTR = {"oracle", "mysql", "spark", "databricks", "hive", "bigquery", "snowflake", "duckdb", "sqlite", "trino",
              "presto", "athena", "clickhouse"}
# DATE + n adds n days there
DATE_PLUS_DAYS = {"postgres", "redshift", "oracle", "snowflake", "spark", "databricks", "hive", "duckdb", "teradata"}
SPARK_FAMILY = {"spark", "databricks", "hive"}


def _rewrite(tree, c, findings, flags):
    S, D = c.S, c.D
    # 0. legacy sources
    if c.legacy:
        for ch in list(tree.find_all(exp.Chr)):  # sqlglot reads CHAR(x) as CHR(x); in Db2 it is a cast
            if ch.expressions:
                findings.append(c.f("db2_char", expr=_short(ch.expressions[0], c.src)))
                ch.replace(exp.Cast(this=ch.expressions[0].copy(), to=exp.DataType.build("VARCHAR(100)")))
        for fn in list(tree.find_all(exp.Anonymous)):
            n = fn.name.lower()
            if n in DB2_CASTS and fn.expressions:
                args = fn.expressions
                t = DB2_CASTS[n]
                if t == "DECIMAL" and len(args) >= 2:
                    t += "(" + ", ".join(a.sql() for a in args[1:3]) + ")"
                fn.replace(exp.Cast(this=args[0].copy(), to=exp.DataType.build(t)))
                if t.startswith("DECIMAL"):
                    findings.append(c.f("db2_decimal", expr=_short(args[0], c.src)))
                elif n in ("char", "varchar", "digits"):
                    findings.append(c.f("db2_char", expr=_short(args[0], c.src)))
                else:
                    findings.append(c.f("db2_cast_fn", name=fn.name.upper()))
            elif n == "days":
                findings.append(c.f("db2_days"))
    if c.src == "teradata" and c.dst not in ("teradata", "snowflake"):
        for fn in list(tree.find_all(exp.Anonymous)):
            n, args = fn.name.lower(), fn.expressions
            new = None
            if n == "zeroifnull" and len(args) == 1:
                new = exp.Coalesce(this=args[0].copy(), expressions=[exp.Literal.number(0)])
            elif n == "nullifzero" and len(args) == 1:
                new = exp.Nullif(this=args[0].copy(), expression=exp.Literal.number(0))
            if new is not None:
                findings.append(c.f("rewritten_function", name=fn.name, target=new.sql(c.dst)))
                fn.replace(new)
    if c.src == "teradata" and c.cross:
        for op in list(tree.find_all(exp.Add, exp.Sub)):
            l, r = op.this, op.expression
            if isinstance(l, (exp.CurrentDate,)) or (isinstance(l, exp.Cast) and l.to.is_type(exp.DataType.Type.DATE)):
                if isinstance(r, exp.Literal) and not r.is_string:
                    findings.append(c.f("td_date_int", expr=_short(op, c.src)))
    # 1. Athena catalog prefix
    if c.src == "athena" and c.dst != "athena":
        for t in list(tree.find_all(exp.Table)):
            cat = t.args.get("catalog")
            if cat is not None and cat.name.lower() == "awsdatacatalog":
                findings.append(c.f("catalog_prefix", name=_table_name(t)))
                t.set("catalog", None)

    # 2. integer division where the source truncates and the target does not
    if S.TYPED_DIVISION and not D.TYPED_DIVISION:
        for d in list(tree.find_all(exp.Div)):
            if not d.args.get("typed"):
                continue
            l, r = d.this, d.expression
            ints = all(isinstance(x, exp.Literal) and not x.is_string and re.fullmatch(r"\d+", x.this) for x in (l, r))
            # a side that holds a decimal literal, a cast to a decimal type or an AVG is not an integer
            real = any(any((isinstance(y, exp.Literal) and not y.is_string and not re.fullmatch(r"\d+", y.this))
                           or (isinstance(y, exp.Cast) and y.to.is_type(*exp.DataType.REAL_TYPES)) or isinstance(y, exp.Avg)
                           for y in x.walk()) for x in (l, r))
            if ints:
                findings.append(c.f("int_div_literal", expr=_short(d, c.src)))
                d.replace(exp.IntDiv(this=l.copy(), expression=r.copy()))
            elif not real:
                findings.append(c.f("int_div", expr=_short(d, c.src)))
    elif not S.TYPED_DIVISION and D.TYPED_DIVISION and tree.find(exp.Div):
        flags.add("div_to_typed")  # sqlglot casts one side; say so

    # 2b. LIKE and text comparison: case rules differ by engine. SQLite (ASCII), MySQL and SQL Server
    # (default collations) ignore case; the rest compare exactly. Found by running both engines.
    ci_src, ci_dst = c.src in CASE_INSENSITIVE, c.dst in CASE_INSENSITIVE
    if ci_src != ci_dst:
        for lk in list(tree.find_all(exp.Like)):
            if ci_src:
                findings.append(c.f("like_case", expr=_short(lk, c.src)))
                lk.set("this", exp.Lower(this=lk.this.copy()))
                lk.set("expression", exp.Lower(this=lk.expression.copy()))
            else:
                findings.append(c.f("like_case_warn", expr=_short(lk, c.src)))

    if (c.src in CI_COLLATION) != (c.dst in CI_COLLATION) and (
            tree.find(exp.Group, exp.Distinct) or any(w.args.get("partition_by") for w in tree.find_all(exp.Window))
            or any(isinstance(x, exp.Literal) and x.is_string for n in tree.find_all(exp.EQ, exp.NEQ, exp.In, exp.LT, exp.GT, exp.LTE, exp.GTE) for x in n.iter_expressions())):
        flags.add("collation_eq")

    # 2c. ROUND of a computed value: DuckDB and SQLite round the binary double, the others the decimal
    if (c.src in ROUND_BINARY) != (c.dst in ROUND_BINARY):
        for r in tree.find_all(exp.Round):
            arg = r.this
            if arg is not None and arg.find(exp.Div, exp.Avg, exp.Mul) and not (c.dst != "sqlite" and isinstance(arg, exp.Cast) and arg.to.is_type(exp.DataType.Type.DECIMAL, exp.DataType.Type.BIGDECIMAL)):
                findings.append(c.f("round_float", expr=_short(arg, c.src)))

    # 2d. DECIMAL with no precision means something different in each engine (Postgres: no limit; MySQL: no decimals)
    if c.src in DECIMAL_DEFAULT and c.dst in DECIMAL_DEFAULT and DECIMAL_DEFAULT[c.src] != DECIMAL_DEFAULT[c.dst]:
        a, b = DECIMAL_DEFAULT[c.src], DECIMAL_DEFAULT[c.dst]
        for dt in list(tree.find_all(exp.DataType)):
            if dt.this == exp.DataType.Type.DECIMAL and not dt.expressions:
                p, sc = a or (38, 10)
                where = _short(dt.parent if dt.parent is not None else dt, c.src)
                if a is None:
                    findings.append(c.f("decimal_unbounded", expr=where, b=f"({b[0]}, {b[1]})", s=b[1]))
                else:
                    findings.append(c.f("decimal_default", expr=where, a=f"({a[0]}, {a[1]})", b=f"({b[0]}, {b[1]})" if b else ""))
                dt.replace(exp.DataType.build(f"DECIMAL({p}, {sc})"))

    # 2e. division details found on real engines
    divs = [d for d in tree.find_all(exp.Div)
            if not any(isinstance(x, exp.Cast) and x.to.is_type(exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT) for x in (d.this, d.expression))]
    if divs and (c.src == "mysql") != (c.dst == "mysql"):
        findings.append(c.f("mysql_div_scale", expr=_short(divs[0], c.src)))
    pg = {"postgres"}
    if (c.src in pg) != (c.dst in pg) and S.TYPED_DIVISION and D.TYPED_DIVISION:
        for d in divs:
            if d.this.find(exp.Sum):
                findings.append(c.f("sum_div", expr=_short(d, c.src), other=DIALECTS[c.dst if c.src in pg else c.src]))
                break

    # 2f. EXTRACT(DOW ...) means a different numbering in each engine (Sunday = 0, Sunday = 1, Monday = 1) and
    # sqlglot passes it through as is. It becomes the source engine's own day-of-week function, which sqlglot
    # already translates with the right offset.
    dow = {"postgres": ("duckdb", "DAYOFWEEK"), "redshift": ("duckdb", "DAYOFWEEK"), "duckdb": ("duckdb", "DAYOFWEEK"),
           "trino": ("trino", "DAY_OF_WEEK"), "presto": ("trino", "DAY_OF_WEEK"), "athena": ("trino", "DAY_OF_WEEK"),
           "spark": ("spark", "DAYOFWEEK"), "databricks": ("spark", "DAYOFWEEK"), "hive": ("spark", "DAYOFWEEK"),
           "tsql": ("spark", "DAYOFWEEK")}  # SQL Server with the default DATEFIRST 7: Sunday = 1
    if c.src in dow and fam(c.src) != fam(c.dst) and c.src != c.dst:
        for ex in list(tree.find_all(exp.Extract)):
            unit = ex.this.name.upper() if isinstance(ex.this, (exp.Var, exp.Identifier, exp.Column)) else ""
            if unit in ("DOW", "DAYOFWEEK", "ISODOW") and ex.expression is not None:
                dia, fn = ("duckdb", "ISODOW") if unit == "ISODOW" and c.src in ("postgres", "redshift", "duckdb") else dow[c.src]
                new = sqlglot.parse_one(f"{fn}(__dow__)", read=dia)
                new.find(exp.Column).replace(ex.expression.copy())
                findings.append(c.f("dow", expr=_short(ex, c.src)))
                ex.replace(new)

    # 2g. small semantics found in review (Dec 2026): each one changes a result without an error, or
    # fails on the target without a word.
    if c.src in ZERO_AS_ONE and c.dst not in ZERO_AS_ONE:
        for sub in list(tree.find_all(exp.Substring)):
            st = sub.args.get("start")
            if isinstance(st, exp.Literal) and not st.is_string and st.this == "0":
                findings.append(c.f("substr_zero", expr=_short(sub, c.src)))
                sub.set("start", exp.Literal.number(1))
                sub.set("zero_start", None)
    if c.src == "tsql" and c.dst != "tsql":
        for dd in list(tree.find_all(exp.DateDiff)):
            unit = (dd.args.get("unit").name if dd.args.get("unit") is not None else "DAY").upper()
            if unit in ("DAY", "DAYS", "DD", "D", "DAYOFYEAR", "DY", "Y"):
                findings.append(c.f("tsql_datediff_day", expr=_short(dd, c.src)))
                for k in ("this", "expression"):
                    dd.set(k, exp.Cast(this=dd.args[k].copy(), to=exp.DataType.build("DATE")))
            elif c.dst not in ("snowflake", "redshift"):
                findings.append(c.f("tsql_datediff", expr=_short(dd, c.src), unit=unit.lower()))
        for ln in list(tree.find_all(exp.Length)):
            if isinstance(ln.parent, exp.Length) or ln.find_ancestor(exp.Trim):
                continue
            findings.append(c.f("tsql_len", expr=_short(ln, c.src)))
            inner = ln.this.this if isinstance(ln.this, exp.Cast) else ln.this
            ln.set("this", exp.Trim(this=inner.copy(), position="TRAILING"))
        for add in list(tree.find_all(exp.Add)):
            if any(isinstance(x, exp.Literal) and x.is_string for x in (add.this, add.expression)):
                findings.append(c.f("tsql_plus_concat", expr=_short(add, c.src)))
                add.replace(exp.DPipe(this=add.this.copy(), expression=add.expression.copy()))
    if c.src == "oracle" and c.dst != "oracle":
        seen = set()
        for lit in list(tree.find_all(exp.Literal)):
            if lit.is_string and lit.this == "":
                host = lit.parent if isinstance(lit.parent, (exp.EQ, exp.NEQ, exp.In)) else lit
                if id(host) not in seen and not isinstance(lit.parent, exp.DPipe):
                    seen.add(id(host))
                    findings.append(c.f("oracle_empty", expr=_short(host, c.src)))
        for dp in list(tree.find_all(exp.DPipe)):
            if dp.args.get("safe") and not isinstance(dp.parent, exp.DPipe):
                parts, stack = [], [dp]
                while stack:
                    n = stack.pop()
                    if isinstance(n, exp.DPipe):
                        stack += [n.expression, n.this]
                    else:
                        parts.append(n)
                if all(isinstance(x, exp.Literal) for x in parts):
                    continue
                findings.append(c.f("oracle_concat_null", expr=_short(dp, c.src)))
                wrapped = [x.copy() if isinstance(x, exp.Literal) else
                           exp.Coalesce(this=x.copy(), expressions=[exp.Literal.string("")]) for x in parts]
                new = wrapped[0]
                for x in wrapped[1:]:
                    new = exp.DPipe(this=new, expression=x)
                dp.replace(new)
        if c.dst not in ("mysql",):
            for sel in list(tree.find_all(exp.Select)):
                fr = sel.args.get("from_") or sel.args.get("from")
                tbl = fr.this if fr is not None else None
                if isinstance(tbl, exp.Table) and tbl.name.lower() == "dual" and not tbl.args.get("db") and not sel.args.get("joins"):
                    findings.append(c.f("oracle_dual"))
                    sel.set("from_" if "from_" in sel.args else "from", None)

    # 2h. second review (Dec 2026): more results that changed without a word, or output the target rejects
    if c.src == "oracle" and c.dst != "oracle":
        if any(col.args.get("join_mark") for col in tree.find_all(exp.Column)):
            for sel in list(tree.find_all(exp.Select)):
                if any(col.args.get("join_mark") for col in sel.find_all(exp.Column)):
                    where = sel.args.get("where")
                    findings.append(c.f("oracle_outer_join", expr=_short(where.this if where else sel, c.src)))
            sqlglot_transforms.eliminate_join_marks(tree)
        for sp in list(tree.find_all(exp.StrPosition)):
            occ, pos = sp.args.get("occurrence"), sp.args.get("position")
            neg = isinstance(pos, exp.Neg) or (isinstance(pos, exp.Literal) and pos.this.startswith("-"))
            if (occ is not None and not (isinstance(occ, exp.Literal) and occ.this == "1")) or neg:
                findings.append(c.f("instr_occurrence", expr=_short(sp, c.src)))
        for col in list(tree.find_all(exp.Column)):
            if col.name.upper() != "ROWNUM" or col.table or col.find_ancestor(exp.Select) is None:
                continue
            sel = col.find_ancestor(exp.Select)
            cmp = col.parent
            where = sel.args.get("where")
            simple = (isinstance(cmp, (exp.LTE, exp.LT)) and cmp.this is col and isinstance(cmp.expression, exp.Literal)
                      and where is not None and where.this is cmp and not sel.args.get("order") and not sel.args.get("limit"))
            if simple:
                n = int(cmp.expression.this) - (1 if isinstance(cmp, exp.LT) else 0)
                findings.append(c.f("rownum_limit"))
                sel.set("where", None)
                sel.set("limit", exp.Limit(expression=exp.Literal.number(n)))
            else:
                findings.append(c.f("rownum", expr=_short(col if cmp is None or isinstance(cmp, exp.Select) else cmp, c.src)))
                break
    if c.src in NEG_SUBSTR and c.dst not in NEG_SUBSTR:
        for sub in list(tree.find_all(exp.Substring)):
            st = sub.args.get("start")
            if isinstance(st, exp.Neg) and isinstance(st.this, exp.Literal) and not st.this.is_string:
                findings.append(c.f("substr_negative", expr=_short(sub, c.src)))
                right = exp.Right(this=sub.this.copy(), expression=st.this.copy())
                ln = sub.args.get("length")
                sub.replace(exp.Substring(this=right, start=exp.Literal.number(1), length=ln.copy()) if ln is not None else right)
            elif isinstance(st, exp.Neg):
                findings.append(c.f("substr_negative_expr", expr=_short(sub, c.src)))
    if c.src == "tsql" and c.dst != "tsql":
        for dt in list(tree.find_all(exp.DataType)):
            if dt.this == exp.DataType.Type.FLOAT:
                p = dt.expressions[0].this.this if dt.expressions and isinstance(dt.expressions[0].this, exp.Literal) else "53"
                if int(p) > 24:
                    findings.append(c.f("tsql_float", expr=_short(dt.parent if dt.parent is not None else dt, c.src)))
                    dt.replace(exp.DataType.build("DOUBLE"))
    if (c.src == "tsql") != (c.dst == "tsql"):
        for av in tree.find_all(exp.Avg):
            arg = av.this
            if isinstance(arg, exp.Cast) or (arg is not None and arg.find(exp.Div, exp.Mul, exp.Cast)) or (
                    isinstance(arg, exp.Literal) and "." in arg.this):
                continue
            findings.append(c.f("tsql_avg_int", expr=_short(av, c.src), other=c.dname if c.src == "tsql" else c.sname))
            break
    if c.src in DATE_PLUS_DAYS and c.dst not in DATE_PLUS_DAYS:
        def _is_date(x):
            return isinstance(x, exp.CurrentDate) or (isinstance(x, exp.Cast) and x.to.is_type(exp.DataType.Type.DATE))
        for op in list(tree.find_all(exp.Add, exp.Sub)):
            a, b = op.this, op.expression
            if _is_date(a) and isinstance(b, exp.Literal) and not b.is_string:
                n = b.copy() if isinstance(op, exp.Add) else exp.Literal.number(-int(b.this))
                findings.append(c.f("date_plus_int", expr=_short(op, c.src)))
                op.replace(exp.DateAdd(this=a.copy(), expression=n, unit=exp.Var(this="DAY")))
    if c.dst == "oracle" and c.src != "oracle":
        for lit in tree.find_all(exp.Literal):
            if lit.is_string and lit.this == "":
                findings.append(c.f("oracle_empty_target", expr=_short(lit.parent if lit.parent is not None else lit, c.src)))
                break
    if c.src in SPARK_FAMILY and c.dst not in SPARK_FAMILY:
        if any(l.args.get("view") for l in tree.find_all(exp.Lateral)):
            findings.append(c.f("lateral_view"))
        ins = tree if isinstance(tree, exp.Insert) else tree.find(exp.Insert)
        if ins is not None and (ins.find(exp.Partition) is not None):
            findings.append(c.f("insert_partition"))

    # 3. ordered array aggregation on Spark-family targets (collect_list has no order)
    if fam(c.dst) == "spark":
        for node in list(tree.find_all(exp.ArrayAgg, exp.WithinGroup)):
            if isinstance(node, exp.WithinGroup):
                if not isinstance(node.this, exp.ArrayAgg) or not isinstance(node.expression, exp.Order):
                    continue
                value, keys = node.this.this, node.expression.expressions
            else:
                if not isinstance(node.this, exp.Order) or isinstance(node.parent, exp.WithinGroup):
                    continue
                value, keys = node.this.this, node.this.expressions
            if len(keys) == 1:
                node.replace(_sort_structs(value, keys[0].this, keys[0].args.get("desc")))
                findings.append(c.f("array_agg_order"))
            else:
                findings.append(c.f("array_agg_order_multi"))

    # 4. functions without a target name (Presto-family names that Spark lacks)
    if fam(c.dst) == "spark":
        for fn in list(tree.find_all(exp.Anonymous)):
            name, args, new = fn.name.lower(), fn.expressions, None
            if name in URL_PART and len(args) == 1:
                new = exp.ParseUrl(this=args[0].copy(), part_to_extract=exp.Literal.string(URL_PART[name]))
            elif name == "url_extract_parameter" and len(args) == 2:
                new = exp.ParseUrl(this=args[0].copy(), part_to_extract=exp.Literal.string("QUERY"), key=args[1].copy())
            elif name == "map_agg" and len(args) == 2:
                new = sqlglot.parse_one("MAP_FROM_ENTRIES(COLLECT_LIST(STRUCT(k, v)))", read="spark")
                new.find(exp.Struct).set("expressions", [args[0].copy(), args[1].copy()])
            elif name == "zip" and len(args) >= 2:
                new = exp.ArraysZip(expressions=[a.copy() for a in args])
            elif name == "geometric_mean" and len(args) == 1:
                new = sqlglot.parse_one("EXP(AVG(LN(x)))", read="spark")
                new.find(exp.Column).replace(args[0].copy())
            elif name == "levenshtein_distance" and len(args) == 2:
                new = exp.Levenshtein(this=args[0].copy(), expression=args[1].copy())
            if new is not None:
                findings.append(c.f("rewritten_function", name=fn.name, target=new.sql(c.dst)))
                fn.replace(new)

    # 5. converted, but can change answers
    if any(not isinstance(x, exp.TryCast) and not x.args.get("safe") and not x.to.is_type(exp.DataType.Type.JSON)
           for x in tree.find_all(exp.Cast)):
        if c.src in STRICT_CAST and c.dst not in STRICT_CAST:
            flags.add("cast_strict_to_lenient")

    if c.src not in STRICT_CAST and c.dst in STRICT_CAST and tree.find(exp.TryCast) and re.search(r"(?<![_\w])CAST\s*\(", _SRC_TEXT.get("t", ""), re.I):
        flags.add("cast_lenient_to_strict")
    if fam(c.dst) == "spark" and fam(c.src) != "spark" and any(x.to.is_type(exp.DataType.Type.JSON) for x in tree.find_all(exp.Cast)):
        findings.append(c.f("cast_json"))
    for b in tree.find_all(exp.Bracket):
        idx = b.expressions[0] if b.expressions else None
        if isinstance(idx, exp.Literal) and idx.is_string:
            if c.src in STRICT_CAST and c.dst not in STRICT_CAST:
                flags.add("map_subscript")
        elif S.INDEX_OFFSET != D.INDEX_OFFSET:
            flags.add("array_index")
    if fam(c.src) == "presto" and fam(c.dst) == "spark":
        for u in tree.find_all(exp.Unnest):
            off = u.args.get("offset")
            if off is not None:
                findings.append(c.f("ordinality", col=getattr(off, "name", "") or "ordinality"))
        for r in tree.find_all(exp.RegexpExtract):
            g = r.args.get("group")
            if g is None or (isinstance(g, exp.Literal) and g.this == "0"):
                flags.add("regexp_group")
        if tree.find(exp.JSONExtract):
            findings.append(c.f("json_extract"))
        if tree.find(exp.DateDiff):
            flags.add("datediff")
    if fam(c.src) == "spark" and fam(c.dst) == "presto":
        if tree.find(exp.JSONExtractScalar) or any(a.name.lower() == "get_json_object" for a in tree.find_all(exp.Anonymous)) \
                or tree.find(exp.JSONExtract):
            findings.append(c.f("json_scalar"))
        if tree.find(exp.Explode, exp.Posexplode):
            findings.append(c.f("explode_emulated"))
    if c.cross:
        for name, cls in (("approx_distinct", exp.ApproxDistinct), ("approx_percentile", exp.ApproxQuantile)):
            if tree.find(cls):
                findings.append(c.f("approx", name=name))
        if tree.find(exp.AtTimeZone, exp.ConvertTimezone) or any(dt.is_type(exp.DataType.Type.TIMESTAMPTZ) for dt in tree.find_all(exp.DataType)):
            findings.append(c.f("timezone"))
        if tree.find(exp.TableSample):
            findings.append(c.f("tablesample"))
        for st in tree.find_all(exp.StrToTime, exp.TimeToStr, exp.StrToDate):
            fmt = st.args.get("format")
            if isinstance(fmt, exp.Literal) and fmt.is_string:
                m = re.findall(r"'([^']*)'", st.sql(c.dst))
                b = re.findall(r"'([^']*)'", st.sql(c.src))
                after, before = (m[-1] if m else "?"), (b[-1] if b else fmt.this)
                # show the pattern as the user wrote it (sqlglot may shorten %H:%i:%s to %T)
                orig = [x for x in re.findall(r"'([^']*%[^']*)'", _SRC_TEXT.get("t", "")) if x[:6] == before[:6]]
                if orig:
                    before = orig[0]
                if before != after:
                    findings.append(c.f("datetime_pattern", before=before, after=after))


def _generate(node, c, pretty=True):
    g = c.D.generator(pretty=pretty, unsupported_level=ErrorLevel.IGNORE)
    sql = g.generate(node)
    return sql, list(dict.fromkeys(g.unsupported_messages))


def _anonymous_names(tree):
    return list(dict.fromkeys(fn.name.lower() for fn in tree.find_all(exp.Anonymous, exp.AnonymousAggFunc)))


# ---------------------------------------------------------------- tables (CREATE TABLE ... (columns))

_TEXT_BIG = {"postgres": "TEXT", "redshift": "VARCHAR(65535)", "snowflake": "VARCHAR", "bigquery": "STRING",
             "spark": "STRING", "databricks": "STRING", "hive": "STRING", "athena": "STRING", "trino": "VARCHAR",
             "presto": "VARCHAR", "tsql": "NVARCHAR(MAX)", "oracle": "CLOB", "mysql": "LONGTEXT", "duckdb": "VARCHAR",
             "clickhouse": "String", "sqlite": "TEXT", "teradata": "CLOB"}
_BINARY = {"postgres": "BYTEA", "redshift": "VARBYTE", "snowflake": "BINARY", "bigquery": "BYTES", "spark": "BINARY",
           "databricks": "BINARY", "hive": "BINARY", "athena": "BINARY", "trino": "VARBINARY", "presto": "VARBINARY",
           "tsql": "VARBINARY(MAX)", "oracle": "BLOB", "mysql": "LONGBLOB", "duckdb": "BLOB", "clickhouse": "String",
           "sqlite": "BLOB", "teradata": "BLOB"}
_JSONT = {"postgres": "JSONB", "redshift": "SUPER", "snowflake": "VARIANT", "bigquery": "JSON", "spark": "STRING",
          "databricks": "STRING", "hive": "STRING", "athena": "STRING", "trino": "JSON", "presto": "JSON",
          "tsql": "NVARCHAR(MAX)", "oracle": "CLOB", "mysql": "JSON", "duckdb": "JSON", "clickhouse": "String",
          "sqlite": "TEXT", "teradata": "JSON"}
_UUID = {"postgres": "UUID", "tsql": "UNIQUEIDENTIFIER", "duckdb": "UUID", "clickhouse": "UUID", "trino": "UUID", "presto": "UUID"}
_NO_ARRAYS = {"tsql", "oracle", "mysql", "sqlite", "teradata", "redshift"}
_UNSIGNED = {"mysql", "clickhouse", "duckdb"}
_IDENTITY_GEN = {"postgres", "oracle", "databricks", "teradata", "tsql", "redshift", "snowflake"}
_KEYS_NONE = {"bigquery", "spark", "hive", "athena", "trino", "presto", "clickhouse"}
_KEYS_INFO = {"snowflake", "redshift", "databricks", "bigquery"}
_VARCHAR_NEEDS_LEN = {"tsql", "mysql", "oracle", "teradata"}
T_ = exp.DataType.Type


def _type_sql(dt, dialect):
    return dt.sql(dialect)


def _ddl_type(dt, col, c, findings):
    """Return the DataType to write for one column (or None to keep it), adding findings."""
    t, dst = dt.this, c.dst
    old = _type_sql(dt, c.src)
    build = lambda s: exp.DataType.build(s, dialect=dst)

    def fixed(new, code="ddl_type"):
        nt = build(new) if isinstance(new, str) else new
        findings.append(c.f(code, col=col, old=old, new=nt.sql(dst)))
        return nt

    def warn(new, why, why_pt):
        nt = build(new) if isinstance(new, str) else new
        f = c.f("ddl_type_warn", col=col, old=old, new=nt.sql(dst), why=why, why_pt=why_pt)
        findings.append(f)
        return nt

    is_max = any(isinstance(p.this, exp.Var) and p.this.name.upper() == "MAX" for p in dt.expressions) or "(MAX)" in old.upper()
    if c.src == "oracle" and t == T_.DATE and dst != "oracle":
        new = {"tsql": "DATETIME2", "mysql": "DATETIME", "bigquery": "DATETIME"}.get(dst, "TIMESTAMP")
        return fixed(new, "ddl_oracle_date")
    if dst == "oracle" and t in (T_.DATETIME, T_.DATETIME2, T_.SMALLDATETIME, T_.TIMESTAMPNTZ):
        return fixed("TIMESTAMP")
    if dst == "oracle" and t == T_.BOOLEAN:
        return fixed("NUMBER(1)")
    if t in (T_.TEXT, T_.LONGTEXT, T_.MEDIUMTEXT) and (c.src in ("tsql", "oracle", "mysql", "teradata") or dst == "mysql") or is_max and t in (T_.VARCHAR, T_.NVARCHAR):
        return fixed(_TEXT_BIG[dst]) if build(_TEXT_BIG[dst]).sql(dst) != old else None
    if t in (T_.VARCHAR, T_.NVARCHAR) and not dt.expressions and dst in _VARCHAR_NEEDS_LEN:
        return fixed(_TEXT_BIG[dst])
    if t in (T_.IMAGE, T_.LONGBLOB, T_.MEDIUMBLOB, T_.BLOB) or (t == T_.VARBINARY and is_max):
        if c.src == dst:
            return None
        return fixed(_BINARY[dst])
    if t in (T_.JSON, T_.JSONB, T_.VARIANT, T_.OBJECT, T_.SUPER):
        new = _JSONT[dst]
        if build(new).sql(dst).upper() == old.upper():
            return None
        if new in ("STRING", "NVARCHAR(MAX)", "CLOB", "TEXT", "String"):
            return warn(new, "JSON is stored as text: read it with the JSON functions of the new engine.",
                        "O JSON fica guardado como texto: leia com as funções de JSON do banco novo.")
        return fixed(new)
    if t in (T_.UUID,) or old.upper() == "UNIQUEIDENTIFIER":
        new = _UUID.get(dst) or ("STRING" if fam(dst) in ("spark", "bigquery") or dst in ("bigquery", "athena") else "VARCHAR(36)")
        return fixed(new) if build(new).sql(dst).upper() != old.upper() else None
    if t in (T_.MONEY, T_.SMALLMONEY):
        return fixed("DECIMAL(19, 4)" if t == T_.MONEY else "DECIMAL(10, 4)")
    if t == T_.BIT and dst != "tsql" and not dt.expressions:
        return fixed("NUMBER(1)" if dst == "oracle" else "BOOLEAN")
    if t in (T_.UTINYINT, T_.USMALLINT, T_.UMEDIUMINT, T_.UINT, T_.UBIGINT) and dst not in _UNSIGNED:
        new = {T_.UTINYINT: "SMALLINT", T_.USMALLINT: "INT", T_.UMEDIUMINT: "INT", T_.UINT: "BIGINT", T_.UBIGINT: "DECIMAL(20, 0)"}[t]
        if c.src == "tsql" and t == T_.UTINYINT:
            return fixed(new)  # SQL Server TINYINT is 0 to 255
        return fixed(new)
    if t in (T_.TINYINT, T_.SMALLINT, T_.INT, T_.BIGINT, T_.MEDIUMINT) and dt.expressions:
        new = exp.DataType(this=t)
        if t == T_.TINYINT and c.src == "mysql" and dt.expressions and dt.expressions[0].this.this == "1":
            return warn(new, "MySQL often uses TINYINT(1) as a true/false flag: use BOOLEAN if that is what it holds.",
                        "O MySQL costuma usar TINYINT(1) como verdadeiro/falso: use BOOLEAN se for o caso.")
        return new  # display width only: no finding needed
    if t in (T_.ENUM, T_.ENUM8, T_.ENUM16, T_.SET):
        vals = [e.name for e in dt.expressions if isinstance(e, exp.Literal)]
        n = max([len(v) for v in vals] or [50])
        new = f"VARCHAR({n})" if dst not in ("bigquery", "spark", "databricks", "hive", "athena") else "STRING"
        return warn(new, "The list of allowed values is gone: add a CHECK rule or test the values on load.",
                    "A lista de valores permitidos sumiu: acrescente uma regra CHECK ou teste os valores na carga.")
    if t == T_.ARRAY and dst in _NO_ARRAYS:
        return warn(_JSONT[dst], "The new engine has no array columns: the array is kept as JSON.",
                    "O banco novo não tem colunas de array: o array fica como JSON.")
    if t == T_.TIMESTAMPLTZ and dst not in ("snowflake", "oracle", "databricks", "spark"):
        new = {"tsql": "DATETIMEOFFSET", "bigquery": "TIMESTAMP", "mysql": "TIMESTAMP"}.get(dst, "TIMESTAMPTZ")
        return fixed(new)
    if dst == "bigquery" and t in (T_.DATETIME, T_.DATETIME2, T_.SMALLDATETIME, T_.TIMESTAMPNTZ) or (
            dst == "bigquery" and t == T_.TIMESTAMP and c.src not in ("bigquery",)):
        return exp.DataType(this=T_.DATETIME)  # BigQuery TIMESTAMP is an instant in UTC; DATETIME is the wall clock
    if t == T_.XML and dst not in ("tsql", "oracle", "postgres"):
        return warn(_TEXT_BIG[dst], "XML is stored as text.", "O XML fica guardado como texto.")
    return None


def _ddl(tree, text, name, c, findings):
    """CREATE TABLE with a column list: types, auto-numbering, keys and storage options for the target."""
    schema = tree.this
    cols = [e for e in schema.expressions if isinstance(e, exp.ColumnDef)]
    props = tree.args.get("properties")
    if props is not None and c.src != c.dst:
        part_cols, what = [], []
        for pr in props.expressions:
            if isinstance(pr, exp.PartitionedByProperty) and isinstance(pr.this, exp.Schema):
                part_cols += [e.copy() for e in pr.this.expressions if isinstance(e, exp.ColumnDef)]
            what.append(pr.key.replace("property", "").replace("_", " ") or "option")
        if part_cols and c.cross:
            for pc in part_cols:
                schema.append("expressions", pc)
            findings.append(c.f("ddl_partition_cols", cols=", ".join(pc.name for pc in part_cols)))
            cols += part_cols
        if c.cross:
            findings.append(c.f("ddl_properties", what=", ".join(dict.fromkeys(what))))
            tree.set("properties", None)

    pk_cols = []
    for cd in cols:
        dt = cd.args.get("kind")
        col = cd.name
        ident = False
        if isinstance(dt, exp.DataType) and dt.this in (T_.SERIAL, T_.BIGSERIAL, T_.SMALLSERIAL):
            cd.set("kind", exp.DataType(this={T_.SERIAL: T_.INT, T_.BIGSERIAL: T_.BIGINT, T_.SMALLSERIAL: T_.SMALLINT}[dt.this]))
            ident = True
        elif isinstance(dt, exp.DataType) and c.src != c.dst:
            new = _ddl_type(dt, col, c, findings)
            if new is not None:
                cd.set("kind", new)
        keep = []
        for cc in cd.args.get("constraints") or []:
            k = cc.args.get("kind")
            if isinstance(k, (exp.GeneratedAsIdentityColumnConstraint, exp.AutoIncrementColumnConstraint)) and not (
                    isinstance(k, exp.GeneratedAsIdentityColumnConstraint) and k.args.get("expression") is not None):
                ident = True
                continue
            if isinstance(k, exp.PrimaryKeyColumnConstraint):
                pk_cols.append(col)
            keep.append(cc)
        cd.set("constraints", keep)
        if ident:
            kt = cd.args.get("kind")
            if c.dst not in ("oracle", "tsql", "snowflake") and isinstance(kt, exp.DataType) and kt.this in (T_.DECIMAL, T_.BIGDECIMAL) and (
                    len(kt.expressions) < 2 or kt.expressions[1].this.this == "0"):
                cd.set("kind", exp.DataType(this=T_.BIGINT))  # auto-numbering needs an integer column there
            if c.dst in _IDENTITY_GEN:
                kind = exp.GeneratedAsIdentityColumnConstraint(this=False, start=exp.Literal.number(1), increment=exp.Literal.number(1))
                cd.set("constraints", [exp.ColumnConstraint(kind=kind)] + list(cd.args.get("constraints") or []))
                findings.append(c.f("ddl_identity", col=col))
            elif c.dst == "mysql":
                cd.set("constraints", [exp.ColumnConstraint(kind=exp.AutoIncrementColumnConstraint())] + list(cd.args.get("constraints") or []))
                findings.append(c.f("ddl_identity", col=col))
            elif c.dst == "sqlite" and col in pk_cols:
                cd.set("kind", exp.DataType(this=T_.INT))
                findings.append(c.f("ddl_identity", col=col))
            else:
                findings.append(c.f("ddl_identity_none", col=col))
        # a column that became BOOLEAN keeps a 0/1 default as FALSE/TRUE
        nk = cd.args.get("kind")
        if isinstance(nk, exp.DataType) and nk.this == T_.BOOLEAN:
            for cc in cd.args.get("constraints") or []:
                k = cc.args.get("kind")
                if isinstance(k, exp.DefaultColumnConstraint) and isinstance(k.this, (exp.Literal, exp.Paren)):
                    v = k.this.this if isinstance(k.this, exp.Paren) else k.this
                    if isinstance(v, exp.Literal) and v.this in ("0", "1"):
                        k.set("this", exp.Boolean(this=v.this == "1"))
    for e in schema.expressions:
        if isinstance(e, (exp.Constraint, exp.PrimaryKey)):
            for pk in e.find_all(exp.PrimaryKey):
                pk_cols += [i.name for i in pk.expressions]

    has_keys = any(isinstance(e, (exp.Constraint, exp.PrimaryKey, exp.ForeignKey, exp.UniqueColumnConstraint)) for e in schema.expressions) or any(
        isinstance(cc.args.get("kind"), (exp.PrimaryKeyColumnConstraint, exp.Reference, exp.UniqueColumnConstraint, exp.CheckColumnConstraint))
        for cd in cols for cc in cd.args.get("constraints") or [])
    if has_keys and c.cross:
        if c.dst in _KEYS_NONE:
            schema.set("expressions", [e for e in schema.expressions if isinstance(e, exp.ColumnDef)])
            for cd in cols:
                cd.set("constraints", [cc for cc in cd.args.get("constraints") or [] if not isinstance(
                    cc.args.get("kind"), (exp.PrimaryKeyColumnConstraint, exp.Reference, exp.UniqueColumnConstraint, exp.CheckColumnConstraint))])
            findings.append(c.f("ddl_keys_dropped"))
        elif c.dst in _KEYS_INFO:
            findings.append(c.f("ddl_keys_info"))
            if c.dst == "databricks":  # a key column must be NOT NULL there
                for cd in cols:
                    if cd.name in pk_cols and not any(isinstance(cc.args.get("kind"), exp.NotNullColumnConstraint) for cc in cd.args.get("constraints") or []):
                        cd.append("constraints", exp.ColumnConstraint(kind=exp.NotNullColumnConstraint()))
    def _rank(cc):
        k = cc.args.get("kind")
        if isinstance(k, exp.NotNullColumnConstraint):
            return 0 if c.dst == "databricks" else 2
        if isinstance(k, (exp.GeneratedAsIdentityColumnConstraint, exp.AutoIncrementColumnConstraint, exp.DefaultColumnConstraint)):
            return 1
        return 3
    for cd in cols:  # Oracle wants DEFAULT and IDENTITY before the constraints; Databricks NOT NULL first
        cd.set("constraints", sorted(cd.args.get("constraints") or [], key=_rank))
    if c.dst == "clickhouse" and c.src != "clickhouse":
        order = "(" + ", ".join(pk_cols) + ")" if pk_cols else "tuple()"
        tree.set("properties", exp.Properties(expressions=[
            exp.EngineProperty(this=exp.var("MergeTree")),
            exp.Order(expressions=[exp.Ordered(this=exp.column(x)) for x in pk_cols]) if pk_cols else exp.Order(expressions=[exp.Ordered(this=exp.Anonymous(this="tuple"))])]))
        findings.append(c.f("ddl_clickhouse_engine", order=order))

    _rewrite(tree, c, findings, set())
    if c.dst == "clickhouse":
        for cd in cols:  # a sorting key cannot be Nullable
            if cd.name in pk_cols and isinstance(cd.args.get("kind"), exp.DataType):
                cd.args["kind"].set("nullable", False)
    try:
        target_sql, unsupported = _generate(tree, c)
    except Exception as e:  # pragma: no cover
        detail = str(e)[:200]
        return {"name": name, "kind": "error", "source": text, "target_sql": "", "select_sql": "", "deps": [],
                "findings": [c.f("parse_error", detail=detail)], "error": detail}
    for u in unsupported:
        findings.append(c.f("unsupported", detail=u))
    findings += [c.f(code, **kw) for code, kw in check.problems(target_sql, c.src, c.dst, text)] if c.target != "abap" else []
    sel = exp.select(*[exp.column(cd.name) for cd in cols]).from_(exp.to_table(name)) if cols else exp.select("*").from_(exp.to_table(name))
    return {"name": name, "kind": "ddl", "source": text, "target_sql": target_sql, "select_sql": sel.sql(c.dst),
            "deps": [], "findings": findings, "error": None}


# ---------------------------------------------------------------- one statement

def _procedure(text, index, c, name_hint):
    m = re.match(r"\s*CREATE\s+(?:OR\s+(?:REPLACE|ALTER)\s+)?(?:(?:NON)?EDITIONABLE\s+)?(PROCEDURE|PROC|FUNCTION|TRIGGER|PACKAGE\s+BODY|PACKAGE|MACRO|TYPE\s+BODY)\s+([\w.\"\[\]`]+)",
                 _strip_comments(text), re.I)
    what = (m.group(1).upper().replace("PROC", "PROCEDURE") if m.group(1).upper() == "PROC" else m.group(1).upper()) if m else "BLOCK"
    name = re.sub(r"[\"\[\]`]", "", m.group(2)) if m else (name_hint or f"block_{index}")
    lines = text.count("\n") + 1
    return {"name": name, "kind": "procedure", "source": text, "target_sql": text, "select_sql": "", "deps": [],
            "findings": [c.f("procedural", what=what.lower(), lines=lines)], "error": None, "proc": what.lower(), "loc": lines}


def convert_statement(text, index, c, name_hint=None, tree=None):
    """tree: an already parsed statement (SAP sources build it themselves); text is then only for the report."""
    findings, flags = [], set()
    if tree is None and PROC_START.match(_strip_comments(text).lstrip()) and not re.match(r"\s*DECLARE\s+\w+\s+CURSOR", text, re.I):
        return _procedure(text, index, c, name_hint)
    if c.legacy:
        text, notes = _db2_normalize(text)
        findings += [c.f(code, **kw) for code, kw in notes]
    try:
        tree = tree if tree is not None else sqlglot.parse_one(text, read=c.src)
    except (ParseError, TokenError) as e:
        detail = str(e).split("\n")[0][:200]
        return {"name": name_hint or f"query_{index}", "kind": "error", "source": text, "target_sql": "", "select_sql": "",
                "deps": [], "findings": [c.f("parse_error", detail=detail)], "error": detail}
    if tree is None:
        return None
    if isinstance(tree, exp.Command):
        if c.cross:
            findings.append(c.f("not_portable", what=_short(tree, c.src, 50)))
        return {"name": name_hint or f"query_{index}", "kind": "command", "source": text, "target_sql": text, "select_sql": "",
                "deps": [], "findings": findings, "error": None}
    src_unknown = set(_anonymous_names(tree))

    kind, name, body = "query", name_hint or f"query_{index}", tree
    if isinstance(tree, exp.Create) and (tree.args.get("kind") or "").upper() in ("VIEW", "TABLE"):
        target = tree.this
        tbl = target.this if isinstance(target, exp.Schema) else target
        if isinstance(tbl, exp.Table):
            cat = tbl.args.get("catalog")
            if c.src == "athena" and cat is not None and cat.name.lower() == "awsdatacatalog":
                tbl.set("catalog", None)
            name = _table_name(tbl)
        kind = "view" if tree.args["kind"].upper() == "VIEW" else "table"
        body = tree.expression
        if kind == "table" and tree.args.get("properties") is not None and c.cross and body is not None:
            findings.append(c.f("ctas"))
            tree.set("properties", None)
        if body is None and kind == "table" and isinstance(target, exp.Schema):
            return _ddl(tree, text, name, c, findings)
        if body is None:
            msg = "CREATE without AS SELECT"
            return {"name": name, "kind": "error", "source": text, "target_sql": "", "select_sql": "", "deps": [],
                    "findings": [c.f("parse_error", detail=msg)], "error": msg}
    elif not name_hint and not getattr(c, "said_not_a_view", False):
        # said once per run: on every statement it buried the findings that matter
        c.said_not_a_view = True
        findings.append(c.f("not_a_view", name=name))

    _SRC_TEXT["t"] = text
    _rewrite(tree, c, findings, flags)

    try:
        target_sql, unsupported = _generate(tree, c)
        select_sql, _ = _generate(body, c)
    except Exception as e:  # pragma: no cover - generator failures are rare
        detail = str(e)[:200]
        return {"name": name, "kind": "error", "source": text, "target_sql": "", "select_sql": "", "deps": [],
                "findings": [c.f("parse_error", detail=detail)], "error": detail}

    for u in unsupported:
        findings.append(c.f("unsupported", detail=u))
    for code in ("array_index", "map_subscript", "regexp_group", "cast_strict_to_lenient", "cast_lenient_to_strict", "div_to_typed"):
        if code in flags:
            findings.append(c.f(code, a=c.S.INDEX_OFFSET, b=c.D.INDEX_OFFSET))
    if "collation_eq" in flags:
        ci, cs = (c.sname, c.dname) if c.src in CI_COLLATION else (c.dname, c.sname)
        findings.append(c.f("collation_eq", ci=ci, cs=cs))
    if "datediff" in flags and c.dst in ("spark", "hive"):
        findings.append(c.f("datediff_version"))
    if re.search(r"\bNULLS\s+(LAST|FIRST)\b", select_sql, re.I) and not re.search(r"\bNULLS\s+(LAST|FIRST)\b", text, re.I):
        findings.append(c.f("nulls_order"))

    # would the target take it? (not for ABAP, where this SQL is only the step before sap.py writes the real one)
    bad = check.problems(target_sql, c.src, c.dst, text) if c.target != "abap" else []
    refused = [kw["name"].lower() for code, kw in bad if code == "missing_function"]

    # functions the target may not have
    try:
        out_tree = sqlglot.parse_one(select_sql, read=c.dst)
        out_unknown = _anonymous_names(out_tree)
    except Exception:
        out_unknown = []
    for n in out_unknown:
        if fam(c.dst) == "spark":
            if n in SPARK_BUILTINS and n not in refused:
                continue
            hint = UNKNOWN_HINTS.get(n)
            f = c.f("unknown_function", name=n, hint=f"Suggested: {hint}." if hint else "Register a UDF with the same name or rewrite the expression.")
            f["pt"] = T["unknown_function"][2].format(name=n, dst=c.dname, hint=(f"Sugestão: {hint}." if hint else "Registre uma UDF com o mesmo nome ou reescreva a expressão."))
            if n in refused:  # one of the source's own functions, not a UDF: the statement cannot run as it is
                f["level"] = "error"
                bad = [b for b in bad if b[1].get("name", "").lower() != n]
            findings.append(f)
        elif c.cross and n in src_unknown:
            f = c.f("passthrough_function", name=n)
            if n in refused:
                f = dict(c.f("missing_function", name=n.upper()), code="passthrough_function")
                bad = [b for b in bad if b[1].get("name", "").lower() != n]
            findings.append(f)
    findings += [c.f(code, **kw) for code, kw in bad]
    # already refused, or a user's own function that only exists in their database: nothing to learn by preparing it
    known_bad = any(f["level"] == "error" or f["code"] in ("unknown_function", "passthrough_function") for f in findings)
    checked = prepare.prepare(select_sql, c.dst) if c.target != "abap" and not known_bad else None
    if checked and checked[1] == "refused":
        findings.append(c.f("engine_refused", engine=DIALECTS[checked[0]], detail=checked[2]))

    ctes = {x.alias_or_name.lower() for x in body.find_all(exp.CTE)}
    deps = []
    for t in body.find_all(exp.Table):
        tn = _table_name(t)
        if tn and tn.lower() not in ctes and tn not in deps:
            deps.append(tn)
    return {"name": name, "kind": kind, "source": text, "target_sql": target_sql, "select_sql": select_sql,
            "deps": deps, "findings": findings, "error": None,
            "prepared_on": checked[0] if checked and checked[1] == "passed" else None}


# ---------------------------------------------------------------- batch

def _order(items, c, findings):
    names = {it["name"].lower(): it for it in items}

    def local_deps(it):
        out = []
        for d in it["deps"]:
            key = d.lower()
            if key in names and key != it["name"].lower():
                out.append(key)
            elif "." not in key:
                match = [n for n in names if n.split(".")[-1] == key]
                if len(match) == 1 and match[0] != it["name"].lower():
                    out.append(match[0])
            else:
                tail = key.split(".")[-1]
                match = [n for n in names if n == tail]
                if len(match) == 1 and match[0] != it["name"].lower():
                    out.append(match[0])
        return list(dict.fromkeys(out))

    graph = {n: local_deps(it) for n, it in names.items()}
    order, state, cycles = [], {}, []

    def visit(n, stack):
        if state.get(n) == 2:
            return
        if state.get(n) == 1:
            cycles.append(stack[stack.index(n):] + [n])
            return
        state[n] = 1
        for d in graph.get(n, []):
            visit(d, stack + [n])
        state[n] = 2
        order.append(n)

    for n in names:
        visit(n, [])
    if cycles:
        findings.append(c.f("cycle", names=" → ".join(names[x]["name"] for x in cycles[0])))
    return [names[n]["name"] for n in order], {names[n]["name"]: [names[d]["name"] for d in graph[n]] for n in names}


def _py_str(sql):
    return '"""\n' + sql.replace("\\", "\\\\").replace('"""', '\\"\\"\\"') + '\n"""'


def _temp_name(name):
    return re.sub(r"[^0-9A-Za-z_]", "_", name.replace(".", "__"))


def _short_name(name):
    return re.sub(r"[^0-9A-Za-z_]", "_", name.split(".")[-1])


def _retarget(sql, dialect, deps, mapping):
    """Point table references that are views of this batch at mapping[dep] (a table expression)."""
    tree = sqlglot.parse_one(sql, read=dialect)
    for t in list(tree.find_all(exp.Table)):
        tn = _table_name(t).lower()
        for dep in deps:
            if tn == dep.lower() or tn == dep.split(".")[-1].lower():
                new = mapping(dep)
                if t.alias:
                    new.set("alias", t.args["alias"].copy())
                t.replace(new)
                break
    return tree.sql(dialect, pretty=True)


def _restore_placeholders(text, placeholders, python_fstring=False):
    for key, src in placeholders:
        text = text.replace(key, "{" + src + "}" if python_fstring else "{{ " + src + " }}")
    return text


def build_outputs(items, order, deps, c, opts):
    allowed = outputs_for(getattr(c, "target", c.dst), c.origin)
    fmt = opts.get("output") or allowed[0]
    if fmt not in allowed:
        fmt = allowed[0]
    by = {it["name"]: it for it in items}
    head = f"generated by Shiftproof {ENGINE_VERSION} (https://telpe.ai/shiftproof/) from {c.sname} to {c.dname}"
    files = []

    if fmt == "sql":
        parts = [f"-- SQL for {c.dname}, {head}", "-- Statements are in dependency order.", ""]
        for n in order:
            it = by[n]
            sql = it["target_sql"]
            if it["kind"] == "query" and (it.get("from_py") or it.get("as_view")):
                sql, _ = _generate(exp.Create(this=exp.to_table(_short_name(n)), kind="VIEW", expression=sqlglot.parse_one(it["select_sql"], read=c.dst), replace=True), c)
            parts += [f"-- {n}", sql + ";", ""]
        files.append({"path": f"shiftproof_{c.dst}.sql", "content": "\n".join(parts)})

    elif fmt == "dbt":
        model = {n: _short_name(n) for n in order}
        seen = {}
        for n in order:  # unique model names
            m = model[n]
            if m in seen.values():
                model[n] = _temp_name(n)
            seen[n] = model[n]
        sources, src_refs = {}, []
        for n in order:
            it = by[n]
            ph_keys = {k for k, _ in (it.get("placeholders") or [])}
            local = deps.get(n, [])
            try:
                tree = sqlglot.parse_one(it["select_sql"], read=c.dst)
            except Exception:
                tree = None
            if tree is None:
                # the converted SQL cannot be read back (a construct the target lacks): keep it as is
                mat = "table" if it["kind"] == "table" else "view"
                files.append({"path": f"models/{model[n]}.sql",
                              "content": f"-- {n}, {head}\n-- Review: references were not turned into ref()/source(); see the report.\n"
                                         f"{{{{ config(materialized='{mat}') }}}}\n\n{it['select_sql'] or it['target_sql']}\n"})
                continue
            ctes = {x.alias_or_name.lower() for x in tree.find_all(exp.CTE)}
            for t in list(tree.find_all(exp.Table)):
                tn = _table_name(t)
                if not tn or not t.name or tn.lower() in ctes:
                    continue
                hit = next((d for d in local if tn.lower() in (d.lower(), d.split(".")[-1].lower())), None)
                db = t.args.get("db").name if t.args.get("db") is not None else "main"
                if hit:
                    ref = f"zzref{list(order).index(hit)}zz"
                elif db in ph_keys or t.name in ph_keys:
                    continue  # built at run time from an f-string: left as a dbt var
                else:
                    sources.setdefault(db, set()).add(t.name)
                    src_refs.append((db, t.name))
                    ref = f"zzsrc{len(src_refs) - 1}zz"
                new = exp.to_table(ref)
                if t.alias:
                    new.set("alias", t.args["alias"].copy())
                t.replace(new)
            sql = tree.sql(c.dst, pretty=True)
            sql = re.sub(r"[`\"\[]?zzref(\d+)zz[`\"\]]?", lambda m: "{{ ref('" + model[order[int(m.group(1))]] + "') }}", sql)
            sql = re.sub(r"[`\"\[]?zzsrc(\d+)zz[`\"\]]?", lambda m: "{{ source('%s', '%s') }}" % src_refs[int(m.group(1))], sql)
            for key, expr in it.get("placeholders") or []:
                var = expr if re.fullmatch(r"[A-Za-z_]\w*", expr) else re.sub(r"\W+", "_", expr).strip("_")
                sql = re.sub(r"[`\"\[]?" + re.escape(key) + r"[`\"\]]?", "{{ var('" + var + "') }}", sql)
            mat = "table" if it["kind"] == "table" else "view"
            files.append({"path": f"models/{model[n]}.sql",
                          "content": f"-- {n}, {head}\n{{{{ config(materialized='{mat}') }}}}\n\n{sql}\n"})
        yml = ["version: 2", "", "sources:"]
        for db in sorted(sources):
            yml += [f"  - name: {db}", f"    schema: {db}", "    tables:"] + [f"      - name: {t}" for t in sorted(sources[db])]
        if not sources:
            yml = ["version: 2", "", "sources: []"]
        files.append({"path": "models/sources.yml", "content": "\n".join(yml) + "\n"})

    elif fmt in ("dataframe", "dataframe_glue"):
        files.append({"path": "shiftproof_glue_job.py" if fmt == "dataframe_glue" else "shiftproof_job.py",
                      "content": _spark_script(items, order, deps, c, opts, glue=(fmt == "dataframe_glue"), head=head, dataframe=True)})

    elif fmt in ("glue", "pyspark"):
        files.append({"path": "shiftproof_glue_job.py" if fmt == "glue" else "shiftproof_job.py",
                      "content": _spark_script(items, order, deps, c, opts, glue=(fmt == "glue"), head=head)})

    elif fmt == "databricks":
        cells = [f"-- Databricks notebook source\n-- MAGIC %md\n-- MAGIC Views {head}. Run top to bottom: each cell builds one view, in dependency order."]
        for n in order:
            it = by[n]
            sql = it["target_sql"]
            if it["kind"] == "query" and not it.get("dml"):
                sql, _ = _generate(exp.Create(this=exp.to_table(_short_name(n)), kind="VIEW", replace=True,
                                              expression=sqlglot.parse_one(it["select_sql"], read=c.dst)), c)
            cells.append(f"-- {n}\n{sql}")
        files.append({"path": "shiftproof_notebook.sql", "content": "\n\n-- COMMAND ----------\n\n".join(cells) + "\n"})

    elif fmt == "athena_deploy":
        lines = [f"# Creates the views in Amazon Athena, {head}", "# Usage: python shiftproof_athena_deploy.py --workgroup primary --output s3://your-bucket/athena-results/",
                 "import argparse", "import time", "", "import boto3", "", "STATEMENTS = ["]
        for n in order:
            lines.append(f'    ("{n}", {_py_str(by[n]["target_sql"])}),')
        lines += ["]", "", "",
                  "def run(client, sql, workgroup, output):",
                  "    qid = client.start_query_execution(QueryString=sql, WorkGroup=workgroup,",
                  "                                       ResultConfiguration={'OutputLocation': output})['QueryExecutionId']",
                  "    while True:",
                  "        state = client.get_query_execution(QueryExecutionId=qid)['QueryExecution']['Status']",
                  "        if state['State'] in ('SUCCEEDED', 'FAILED', 'CANCELLED'):",
                  "            return state",
                  "        time.sleep(1)",
                  "", "",
                  "if __name__ == '__main__':",
                  "    p = argparse.ArgumentParser()",
                  "    p.add_argument('--workgroup', default='primary')",
                  "    p.add_argument('--output', required=True)",
                  "    p.add_argument('--region', default=None)",
                  "    a = p.parse_args()",
                  "    athena = boto3.client('athena', region_name=a.region)",
                  "    for name, sql in STATEMENTS:",
                  "        st = run(athena, sql, a.workgroup, a.output)",
                  "        print(name, st['State'], st.get('StateChangeReason', ''))",
                  "        if st['State'] != 'SUCCEEDED':",
                  "            raise SystemExit(1)", ""]
        files.append({"path": "shiftproof_athena_deploy.py", "content": "\n".join(lines)})
    elif fmt == "parity":
        files.append({"path": "shiftproof_checks.sql", "content": parity_checks(items, order, c, head)})

    if fmt in ("sql", "databricks", "athena_deploy", "parity"):
        for f in files:
            for it in items:
                for key, expr in it.get("placeholders") or []:
                    f["content"] = re.sub(r"[`\"\[]?" + re.escape(key) + r"[`\"\]]?",
                                          (lambda m, e=expr: e) if c.origin in ("cobol", "abap") else "{{ " + expr + " }}", f["content"])
    return fmt, files


def _restore_hostvars(text, placeholders):
    for key, src in placeholders:
        text = re.sub(r"[`\"\[]?" + re.escape(key) + r"[`\"\]]?", lambda m, e=src: e, text)
    return text


# ---------------------------------------------------------------- assessment

# Rough effort per statement, in hours, by what the report says about it. Plain numbers on purpose:
# teams replace them with their own after the first sprint.
EFFORT = {"clean": 0.1, "fixed": 0.25, "unverified": 0.5, "warning": 1.0, "error": 3.0, "procedure": 4.0, "command": 0.5}


def _status(it):
    if it["kind"] == "procedure":
        return "procedure"
    if it["kind"] == "command":
        return "command"
    levels = {f["level"] for f in it["findings"]}
    for lv in ("error", "warning"):
        if lv in levels:
            return lv
    if it.get("unverified"):
        return "unverified"
    return "fixed" if "fixed" in levels else "clean"


def assessment(result, lang="en"):
    """Inventory, readiness and a rough effort estimate for the whole input. Returns (markdown, csv)."""
    r = json.loads(result) if isinstance(result, str) else result
    pt = lang == "pt"
    items = r["items"]
    rows, by_status, codes, funcs, external = [], {}, {}, {}, []
    defined = {it["name"].lower() for it in items}
    for it in items:
        st = _status(it)
        loc = it.get("loc") or (it["source"].count("\n") + 1)
        hours = EFFORT[st] + (0.5 * (loc // 20) if st == "procedure" else 0)
        by_status[st] = by_status.get(st, 0) + 1
        for f in it["findings"]:
            codes[f["code"]] = codes.get(f["code"], 0) + 1
        own = it["name"].split(".")[-1].upper()
        for fn in re.findall(r"\b([A-Za-z_][\w]*)\s*\(", _strip_comments(it["source"])):
            u = fn.upper()
            if u != own and u not in ("SELECT", "FROM", "IN", "AS", "VALUES", "EXISTS", "OVER", "AND", "OR", "ON", "USING", "INTO", "TABLE", "VIEW", "WHERE", "JOIN", "NOT"):
                funcs[u] = funcs.get(u, 0) + 1
        for d in it.get("deps") or []:
            if d.lower() not in defined and d not in external:
                external.append(d)
        rows.append((it["name"], it["kind"], it.get("line", ""), loc, st,
                     sum(1 for f in it["findings"] if f["level"] == "error"), sum(1 for f in it["findings"] if f["level"] == "warning"),
                     " ".join(dict.fromkeys(f["code"] for f in it["findings"])), round(hours, 2)))
    n = len(items) or 1
    auto = by_status.get("clean", 0) + by_status.get("fixed", 0)
    review = sum(by_status.get(x, 0) for x in ("warning", "command", "unverified"))
    manual = by_status.get("error", 0) + by_status.get("procedure", 0)
    readiness = round(100 * (auto + 0.5 * review) / n)
    total_h = round(sum(x[-1] for x in rows), 1)
    src = LEGACY.get(r["source"]) or DIALECTS.get(r["source"], r["source"])
    if r["source"] == PYSPARK:
        src = "PySpark"
    dst = _name(r["target"])
    W = (lambda en, ptx: ptx if pt else en)
    L = [f"# {W('Migration assessment', 'Avaliação de migração')}: {src} → {dst}", "",
         W(f"Generated by Shiftproof {ENGINE_VERSION}. Every statement was converted and checked; nothing left this machine.",
           f"Gerado pelo Shiftproof {ENGINE_VERSION}. Cada comando foi convertido e conferido; nada saiu desta máquina."), "",
         *_executive_md(executive(items, dict(_numbers(items)), src=src, dst=dst, lang=lang), lang),
         f"## {W('Summary', 'Resumo')}", "",
         f"| | |", "|---|---|",
         f"| {W('Statements', 'Comandos')} | {len(items)} |",
         f"| {W('Lines of SQL', 'Linhas de SQL')} | {sum(x[3] for x in rows)} |",
         f"| {W('Converted automatically', 'Convertidos automaticamente')} | {auto} ({round(100 * auto / n)}%) |",
         f"| {W('Converted, need a check', 'Convertidos, precisam de conferência')} | {review} ({round(100 * review / n)}%) |",
         f"| {W('Need manual work (errors, procedures)', 'Precisam de trabalho manual (erros, procedures)')} | {manual} ({round(100 * manual / n)}%) |",
         f"| {W('Readiness score', 'Prontidão')} | **{readiness}%** |",
         f"| {W('Rough effort', 'Esforço aproximado')} | **{total_h} h** |", "",
         W("Effort uses fixed rates per statement (clean 0.1 h, fixed 0.25 h, to check 1 h, error 3 h, procedure 4 h + 0.5 h per 20 lines). Replace them with your team's numbers.",
           "O esforço usa valores fixos por comando (limpo 0,1 h, corrigido 0,25 h, conferir 1 h, erro 3 h, procedure 4 h + 0,5 h a cada 20 linhas). Troque pelos números da sua equipe."), ""]
    if codes:
        L += [f"## {W('Most frequent findings', 'Achados mais frequentes')}", "", f"| {W('Finding', 'Achado')} | {W('Count', 'Quantidade')} |", "|---|---|"]
        L += [f"| `{k}` | {v} |" for k, v in sorted(codes.items(), key=lambda x: -x[1])[:12]] + [""]
    if funcs:
        L += [f"## {W('Functions used', 'Funções usadas')}", "", ", ".join(f"`{k}` ×{v}" for k, v in sorted(funcs.items(), key=lambda x: (-x[1], x[0]))[:40]), ""]
    if external:
        L += [f"## {W('Tables and views read but not defined here', 'Tabelas e views lidas mas não definidas aqui')}", "",
              W("These must exist on the target before the migrated code runs:", "Precisam existir no destino antes do código migrado rodar:"), "",
              ", ".join(f"`{x}`" for x in external[:200]), ""]
    order = {"procedure": 0, "error": 1, "warning": 2, "command": 3, "unverified": 4, "fixed": 5, "clean": 6}
    L += [f"## {W('Statements, hardest first', 'Comandos, do mais difícil para o mais fácil')}", "",
          f"| {W('Name', 'Nome')} | {W('Kind', 'Tipo')} | {W('Line', 'Linha')} | {W('Lines', 'Linhas')} | Status | h |", "|---|---|---|---|---|---|"]
    L += [f"| `{x[0]}` | {x[1]} | {x[2]} | {x[3]} | {x[4]} | {x[8]} |" for x in sorted(rows, key=lambda x: (order[x[4]], -x[3]))] + [""]
    head = "name,kind,line,lines,status,errors,warnings,findings,est_hours"

    def q(v):
        v = str(v)
        return '"' + v.replace('"', '""') + '"' if any(ch in v for ch in ',"\n') else v
    csv = "\n".join([head] + [",".join(q(v) for v in x) for x in rows]) + "\n"
    return "\n".join(L), csv


def _output_columns(select_sql, dialect):
    tree = sqlglot.parse_one(select_sql, read=dialect)
    while isinstance(tree, exp.SetOperation):
        tree = tree.this
    if not isinstance(tree, exp.Select):
        return []
    cols = []
    for e in tree.expressions:
        if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
            return []
        n = e.alias_or_name
        if n and n not in cols:
            cols.append(n)
    return cols


def fingerprint(name, select_sql, kind, dialect, out_dialect, max_cols=20):
    """A query that sums up a result set: row count, then non-NULL and distinct counts per column.
    The same fingerprint run on two engines must give the same numbers."""
    cols = _output_columns(select_sql, dialect)[:max_cols]
    proj = [exp.alias_(exp.Count(this=exp.Star()), "row_count")]
    for col in cols:
        ident = exp.column(col, quoted=True)
        safe = re.sub(r"\W+", "_", col).strip("_").lower() or "col"
        proj.append(exp.alias_(exp.Count(this=ident.copy()), f"{safe}__non_null"))
        val = ident.copy()
        if out_dialect in BINARY_DISTINCT:  # case-insensitive collation: count 'A' and 'a' apart, like the other engine
            val = exp.Cast(this=val, to=exp.DataType.build(BINARY_DISTINCT[out_dialect], dialect=out_dialect))
        proj.append(exp.alias_(exp.Count(this=exp.Distinct(expressions=[val])), f"{safe}__distinct"))
    if kind == "query":
        src = exp.Subquery(this=sqlglot.parse_one(select_sql, read=dialect), alias=exp.TableAlias(this=exp.to_identifier("q")))
    else:
        src = exp.to_table(name)
    return exp.select(*proj).from_(src).sql(out_dialect, pretty=True), cols


def parity_checks(items, order, c, head):
    by = {it["name"]: it for it in items}
    L = [f"-- Parity checks {head}.",
         f"-- Run each pair after the objects exist on both engines. Every number must match:",
         f"-- the row count, and the non-NULL and distinct counts of each column.",
         f"-- A difference points at the column to inspect. Approximate functions can differ slightly.", ""]
    for n in order:
        it = by[n]
        try:
            is_query = isinstance(sqlglot.parse_one(it["select_sql"], read=c.dst), exp.Query)
        except Exception:
            is_query = False
        if not is_query:
            L += [f"-- {n}: not a query (INSERT / UPDATE / DELETE): compare the tables it changes instead.", ""]
            continue
        try:
            src_q, cols = fingerprint(n, it["select_sql"], it["kind"], c.dst, c.src)
            dst_q, _ = fingerprint(n, it["select_sql"], it["kind"], c.dst, c.dst)
        except Exception as e:  # pragma: no cover
            L += [f"-- {n}: could not build a fingerprint ({str(e)[:80]})", ""]
            continue
        note = "" if cols else "  (SELECT * or no named columns: row count only)"
        L += [f"-- ==== {n}{note}", f"-- on {c.sname}:", src_q + ";", "", f"-- on {c.dname}:", dst_q + ";", ""]
    return "\n".join(L)


REPORT_WORDS = {
    "en": {"head": "Shiftproof report", "summary": "{n} statement(s) · {error} error · {warning} to check · {fixed} fixed · {info} notes",
           "line": "line", "ok": "converted as is", "unverified": "converted, not verified on this route",
           "error": "error", "warning": "check", "fixed": "fixed", "info": "note"},
    "pt": {"head": "Relatório do Shiftproof", "summary": "{n} instrução(ões) · {error} erro · {warning} a conferir · {fixed} corrigido · {info} notas",
           "line": "linha", "ok": "convertido como está", "unverified": "convertido, não verificado nesta rota",
           "error": "erro", "warning": "conferir", "fixed": "corrigido", "info": "nota"},
}


def report_markdown(result, lang="en"):
    """The migration report as Markdown (for tickets, pull requests and CI summaries)."""
    r = json.loads(result) if isinstance(result, str) else result
    lang = lang if lang in REPORT_WORDS else "en"
    w = REPORT_WORDS[lang]
    icon = {"error": "🔴", "warning": "🟠", "fixed": "🟢", "info": "🔵"}
    src, dst = LEGACY.get(r["source"]) or DIALECTS.get(r["source"], r["source"]), _name(r["target"])
    if r["source"] == PYSPARK:
        src = "PySpark"
    L = [f"## {w['head']}: {src} → {dst}", "", w["summary"].format(n=len(r["items"]), **r["counts"]), ""]
    notes = ([r["route_note"]] if r.get("route_note") else []) + r["batch_findings"]
    for f in notes:
        L.append(f"- {icon[f['level']]} {f[lang]}")
    if notes:
        L.append("")
    for it in r["items"]:
        L.append(f"### `{it['name']}` ({w['line']} {it['line']})")
        if not it["findings"]:
            L.append(("- ⚪ " + w["unverified"]) if it.get("unverified") else ("- ✅ " + w["ok"]))
        for f in sorted(it["findings"], key=lambda f: ["error", "warning", "fixed", "info"].index(f["level"])):
            L.append(f"- {icon[f['level']]} **{w[f['level']]}**: {f[lang]}")
        L.append("")
    return "\n".join(L)


def _spark_script(items, order, deps, c, opts, glue, head, dataframe=False):
    mode = opts.get("mode", "materialize")
    target_db = (opts.get("target_db") or "").strip() or "analytics"
    s3 = (opts.get("s3_path") or "").strip().rstrip("/") or "s3://your-bucket/warehouse"
    by = {it["name"]: it for it in items}
    L = [f"# {'AWS Glue PySpark job' if glue else 'PySpark job'} {head}.",
         f"# Target: {'AWS Glue 4.0+ (Spark 3.3+)' if glue else 'Spark 3.3+ (spark-submit, EMR, Dataproc, Kubernetes)'}. Review the migration report before running in production.",
         "import sys", ""]
    if dataframe:
        L[1:1] = ["# Written with the DataFrame API. F.expr(...) keeps a Spark SQL expression that has no plain DataFrame",
                  "# equivalent, so it runs exactly as the SQL would; a query kept whole as spark.sql(...) says why above it."]
    if glue:
        params = ["JOB_NAME"] + (["TARGET_DATABASE", "TARGET_PATH"] if mode == "materialize" else [])
        L += ["from awsglue.context import GlueContext", "from awsglue.job import Job", "from awsglue.utils import getResolvedOptions",
              "from pyspark.context import SparkContext", "",
              f"args = getResolvedOptions(sys.argv, {params!r})", "sc = SparkContext()", "glue_context = GlueContext(sc)",
              "spark = glue_context.spark_session", "job = Job(glue_context)", 'job.init(args["JOB_NAME"], args)', ""]
        if mode == "materialize":
            L += [f"# Job parameters: --TARGET_DATABASE {target_db} --TARGET_PATH {s3}",
                  'TARGET_DATABASE = args["TARGET_DATABASE"]', 'TARGET_PATH = args["TARGET_PATH"].rstrip("/")', ""]
    else:
        L += ["import argparse", "", "from pyspark.sql import SparkSession", "",
              "p = argparse.ArgumentParser()",
              f'p.add_argument("--target-database", default="{target_db}")',
              f'p.add_argument("--target-path", default="{s3}")',
              "args = p.parse_args()",
              'spark = SparkSession.builder.appName("shiftproof").enableHiveSupport().getOrCreate()',
              "TARGET_DATABASE = args.target_database", 'TARGET_PATH = args.target_path.rstrip("/")', ""]
    L += ['# Keep timestamps on the same clock as the source engine.', 'spark.conf.set("spark.sql.session.timeZone", "UTC")', ""]
    temp = {n: _temp_name(n) for n in order}
    if dataframe:
        at = next(i for i, x in enumerate(L) if x in ("from pyspark.sql import SparkSession", "from pyspark.context import SparkContext")) + 1
        L[at:at] = ["from pyspark.sql import functions as F", "from pyspark.sql.window import Window"]
        return "\n".join(L + _dataframe_body(items, order, deps, c, opts, temp, glue))
    L += ["# Views in dependency order: each one can read the ones above it.", "VIEWS = ["]
    params = []
    for n in order:
        it = by[n]
        try:
            sql = _retarget(it["select_sql"], c.dst, deps.get(n, []), lambda d: exp.to_table(temp[d]))
        except Exception:  # pragma: no cover
            sql = it["select_sql"]
        ph = it.get("placeholders") or []
        if ph:
            params += [p for p in ph if p not in params]
            sql = sql.replace("{", "{{").replace("}", "}}")
            sql = _restore_placeholders(sql, ph, python_fstring=True)
            L.append(f'    ("{n}", "{temp[n]}", f{_py_str(sql)}),')
        else:
            L.append(f'    ("{n}", "{temp[n]}", {_py_str(sql)}),')
    L.append("]")
    if params:
        L.insert(L.index("VIEWS = ["), "# Placeholders that came from f-strings in the original script: set them here.\n"
                 + "\n".join(f"{src} = None  # TODO" for _, src in params if re.fullmatch(r"[A-Za-z_]\w*", src)) + "\n")
    L += ["", "for name, temp_view, sql in VIEWS:", "    df = spark.sql(sql)", "    df.createOrReplaceTempView(temp_view)"]
    if mode == "materialize":
        L += ['    table = name.split(".")[-1]', '    (df.write.mode("overwrite").format("parquet")', '        .option("path", f"{TARGET_PATH}/{table}")',
              '        .saveAsTable(f"{TARGET_DATABASE}.{table}"))', '    print(f"wrote {TARGET_DATABASE}.{table}")']
    else:
        L += ['    print(f"registered temp view {temp_view}")']
    L += ["", "job.commit()" if glue else "spark.stop()", ""]
    return "\n".join(L)


def _dataframe_body(items, order, deps, c, opts, temp, glue):
    """The views and queries of the batch as DataFrame code, in dependency order (see dataframe.py)."""
    import dataframe as dfm
    mode = opts.get("mode", "materialize")
    by = {it["name"]: it for it in items}
    L, names, used, kept = [], {}, set(), 0
    for n in order:
        it = by[n]
        var = re.sub(r"\W", "_", _short_name(n)).lower()
        if not re.match(r"[a-z_]", var):
            var = "q_" + var
        base, k = var, 2
        while var in used or var in ("spark", "args", "sys", "job", "sc", "F", "Window", "argparse"):
            var, k = f"{base}_{k}", k + 1
        used.add(var)
        sql = it["select_sql"]
        ph = it.get("placeholders") or []
        is_select = re.match(r"\s*(SELECT|WITH|\()", sql, re.I) is not None
        L.append(f"# {n}")
        code, why = None, None
        write_to = None
        if ph:
            why = "the SQL is built from Python variables"
        elif not is_select:
            try:
                tree = sqlglot.parse_one(sql, read=c.dst)
            except Exception:
                tree = None
            if (isinstance(tree, exp.Insert) and isinstance(tree.this, exp.Table) and isinstance(tree.expression, exp.Query)
                    and not tree.args.get("where") and not tree.args.get("conflict")):
                try:
                    pre, body, _ = dfm.to_dataframe(tree.expression.sql(c.dst), names, var)
                    L += pre
                    code = body
                    write_to = (_table_name(tree.this), bool(tree.args.get("overwrite")))
                except dfm.Fallback as e:
                    why = str(e)
                except Exception:
                    why = "a query shape this version does not write as DataFrame code"
            else:
                what = (tree.key.upper() if tree is not None else "this statement")
                if tree is not None and what in ("UPDATE", "DELETE", "MERGE"):
                    it["findings"].append(c.f("df_dml", what=what))
                why = why or ""
        else:
            try:
                pre, body, _ = dfm.to_dataframe(sql, names, var)
                L += pre
                code = body
            except dfm.Fallback as e:
                why = str(e)
            except Exception:
                why = "a query shape this version does not write as DataFrame code"
        if code is None:
            if why:
                it["findings"].append(c.f("df_sql_kept", why=why))
                L.append(f"# Kept as Spark SQL: {why}.")
                kept += 1
            try:
                rs = _retarget(sql, c.dst, deps.get(n, []), lambda d: exp.to_table(temp[d]))
            except Exception:  # pragma: no cover
                rs = sql
            if ph:
                rs = _restore_placeholders(rs.replace("{", "{{").replace("}", "}}"), ph, python_fstring=True)
                code = f"spark.sql(f{_py_str(rs)})"
                L.insert(0, "# Placeholders that came from f-strings in the original script: set them here.\n"
                         + "\n".join(f"{src} = None  # TODO" for _, src in ph if re.fullmatch(r"[A-Za-z_]\w*", src)) + "\n")
            else:
                code = f"spark.sql({_py_str(rs)})"
        if not is_select and write_to is None:
            L += [code, ""]
            continue
        if write_to:
            L += [f"{var} = {code}", f"{var}.write.insertInto({write_to[0]!r}, overwrite={write_to[1]})",
                  f'print("inserted into {write_to[0]}")', ""]
            continue
        L += [f"{var} = {code}", f"{var}.createOrReplaceTempView({temp[n]!r})"]
        names[n.lower()] = var
        names.setdefault(n.split(".")[-1].lower(), var)
        if mode == "materialize":
            table = n.split(".")[-1]
            L += [f'({var}.write.mode("overwrite").format("parquet")', f'    .option("path", f"{{TARGET_PATH}}/{table}")',
                  f'    .saveAsTable(f"{{TARGET_DATABASE}}.{table}"))', f'print(f"wrote {{TARGET_DATABASE}}.{table}")']
        L.append("")
    L += ["job.commit()" if glue else "spark.stop()", ""]
    return L


# ---------------------------------------------------------------- SAP items

# PostgreSQL is only the carrier for SAP SQL here, so findings about PostgreSQL's own behaviour do not apply.
_NOT_FOR_SAP = {"sum_div", "int_div", "int_div_literal", "div_to_typed"}


def _abap_item(x, index, c, opts, ddic):
    """One item extracted by sap.py -> a normal item, converted to the target."""
    import sap
    if x.get("kind") == "procedure":
        lines = x.get("loc") or (x["text"].count("\n") + 1)
        return {"name": x["proc"], "kind": "procedure", "source": x["text"], "target_sql": x["text"], "select_sql": "", "deps": [],
                "findings": x["findings"], "error": None, "proc": "abap", "loc": lines, "_ph": []}
    sql, findings, ph, name, flags = sap.to_sql(x, c, opts, ddic)
    tree = flags.get("tree")
    name = name or f"abap_line_{x['line']}"
    if flags.get("raw"):
        detail = "not read as SQL"
        it = {"name": name, "kind": "error", "source": sql, "target_sql": "", "select_sql": "", "deps": [],
              "findings": findings + ([c.f("parse_error", detail=sql[:200])] if not any(f["level"] == "error" for f in findings) else []),
              "error": detail, "_ph": ph}
        return it
    it = convert_statement(sql, index, c, name_hint=name, tree=tree)
    if it is None:
        return None
    seen, merged = set(), []
    for f in findings + [f for f in it["findings"] if f["code"] not in _NOT_FOR_SAP]:
        if (f["code"], f["en"]) not in seen:
            seen.add((f["code"], f["en"]))
            merged.append(f)
    it["findings"] = merged
    it["source"] = x.get("source_text") or it["source"]
    if flags.get("as_view") and it["kind"] == "query" and re.match(r"\s*(SELECT|WITH|\()", it["source"], re.I):
        it["as_view"] = True
    if it["kind"] == "query" and not re.match(r"\s*(SELECT|WITH|\()", sql, re.I):
        it["dml"] = True
    it["_ph"] = ph
    return it


# ---------------------------------------------------------------- entry point

# Names people type for an engine, mapped to the one the engine uses.
ALIASES = {"sqlserver": "tsql", "mssql": "tsql", "sql_server": "tsql", "azuresql": "tsql", "synapse": "tsql", "postgresql": "postgres",
           "pg": "postgres", "psql": "postgres", "sparksql": "spark", "spark_sql": "spark", "bq": "bigquery", "ora": "oracle",
           "plsql": "oracle", "mariadb": "mysql", "glue": PYSPARK, "sap": "abap"}


def _engine_name(value, side):
    """The engine named in the options. An unknown name used to fall back to Athena or Spark without a word:
    now it is an error that lists the names that work."""
    v = str(value or "").strip().lower().replace("-", "_")
    v = ALIASES.get(v, v)
    ok = set(DIALECTS) | (set(LEGACY) | set(SAP) | {PYSPARK} if side == "source" else set(TARGETS_EXTRA))
    if v not in ok:
        raise ValueError(f"unknown {side} engine '{value}'. Use one of: {', '.join(sorted(ok))}")
    return v


def convert(text, options_json="{}"):
    opts = json.loads(options_json or "{}")
    src = _engine_name(opts.get("source") or "athena", "source")
    dst = _engine_name(opts.get("target") or "spark", "target")
    from_py, from_cobol, from_abap = src == PYSPARK, src == "cobol", src == "abap"
    to_abap, to_py = dst == "abap", dst == PYSPARK
    c = Ctx("spark" if from_py else "postgres" if from_abap else src, "postgres" if to_abap else "spark" if to_py else dst)
    c.origin, c.target = src, dst
    if to_abap:
        c.dname, c.cross = "SAP ABAP", True
    if to_py:
        c.dname = "PySpark"
    if from_py:
        c.sname = "PySpark (Spark SQL)"
    if from_abap:
        c.sname, c.legacy, c.cross = "SAP ABAP", False, True
    fmt_req = opts.get("output")
    # The assessment is about the whole codebase, so the free per-run limit does not apply to it.
    limit = 0 if fmt_req == "assessment" else int(opts.get("limit") or 0)
    batch_findings, cobol_meta = [], None
    text = text or ""

    if from_py:
        stmts, notes = extract_pyspark(text)
        for code, kw in notes:
            batch_findings.append(c.f(code, **kw))
        raw = [(line, s, name, ph) for line, name, s, ph in stmts]
    elif from_cobol:
        stmts, notes, cobol_meta = extract_cobol(text)
        for code, kw in notes:
            if code == "cobol_sqlcode":
                extra = " (Oracle Pro*COBOL: +1403 for no rows unless MODE=ANSI)" if dst == "oracle" else ""
                extra_pt = " (Oracle Pro*COBOL: +1403 para nenhuma linha, a não ser com MODE=ANSI)" if dst == "oracle" else ""
                kw = dict(kw, extra=extra, extra_pt=extra_pt)
            batch_findings.append(c.f(code, **kw))
        if stmts:
            how = PRECOMPILER.get(dst)
            en, ptx = how if how else (NO_PRECOMPILER[0].format(dst=c.dname), NO_PRECOMPILER[1].format(dst=c.dname))
            batch_findings.append(c.f("cobol_precompiler", how=en, how_pt=ptx))
        raw = [(line, s, name, ph) for line, name, s, ph in stmts]
    elif from_abap:
        import sap
        ddic = sap.Ddic()
        sap.load_context(opts.get("sap_context") or "", ddic)
        abap_raw, notes = sap.extract(text, c, opts, ddic)
        for code, kw in notes:
            batch_findings.append(kw if code == "__finding__" else sap.finding(c, code, **kw))
        raw = [(x["line"], x, None, []) for x in abap_raw]
    else:
        if src == "teradata":
            text, cmds = strip_bteq(text)
            if cmds:
                batch_findings.append(c.f("bteq", cmds=", ".join(f".{k} ×{v}" for k, v in sorted(cmds.items()))))
        raw = [(line, s, None, []) for line, s in split_statements(text, c.src)]

    total = len(raw)
    truncated = bool(limit and total > limit)
    raw = raw[:limit] if truncated else raw

    items, seen = [], {}
    for i, (line, s, name, ph) in enumerate(raw, 1):
        if from_abap:
            it = _abap_item(s, i, c, opts, ddic)
            ph = it.pop("_ph", [])
        else:
            it = convert_statement(s, i, c, name_hint=name)
        if it is None:
            continue
        it["line"] = line
        it["index"] = i - 1
        if ph:
            it["placeholders"] = ph
            if from_cobol:
                it["findings"].insert(0, c.f("cobol_host_vars", vars=", ".join(dict.fromkeys(p[1] for p in ph))))
            elif from_abap:
                pass
            else:
                it["findings"].insert(0, c.f("py_fstring", vars=", ".join("{" + p[1] + "}" for p in ph)))
        if from_py:
            it["from_py"] = True
        key = it["name"].lower()
        if key in seen and it["kind"] not in ("error", "procedure", "command"):
            batch_findings.append(c.f("dup_view", name=it["name"]))
            items[seen[key]]["superseded"] = True
        seen[key] = len(items)
        items.append(it)
    if from_cobol:
        by_index = {it["index"]: it for it in items}
        for b in cobol_meta["blocks"]:
            it = by_index.get(b["sql_index"]) if b["sql_index"] is not None else None
            if it is not None:
                if b.get("into"):
                    it["findings"].append(c.f("cobol_into", vars=", ".join(b["into"])))
                if b.get("suffix"):
                    it["findings"].append(c.f("cobol_cursor_clause", clause=b["suffix"].strip()))
                if it["kind"] != "error" and it.get("target_sql"):
                    try:
                        flat, _ = _generate(sqlglot.parse_one(it["target_sql"], read=c.dst), c, pretty=False)
                    except Exception:
                        flat = " ".join(it["target_sql"].split())
                    it["flat_sql"] = _restore_hostvars(flat, it.get("placeholders") or [])
    items = [it for it in items if not it.get("superseded")]
    if to_abap:
        import sap
        names, used = {}, set()
        for it in items:
            if it["kind"] not in ("error", "procedure", "command") and it.get("target_sql"):
                sap.render_item(it, c, names, used, prefer_cds=fmt_req != "abap")
    live = [it for it in items if it["kind"] not in ("error", "procedure", "command", "ddl")]
    tables = [it for it in items if it["kind"] == "ddl"]
    order, deps = _order(live, c, batch_findings) if live else ([], {})
    files = []
    allowed = outputs_for(dst, src)
    fmt = fmt_req if fmt_req in allowed else allowed[0]
    if to_abap:
        import sap
        if fmt != "assessment":
            allx = tables + live
            order_all = [it["name"] for it in tables] + order
            files = sap.abap_outputs(allx, order_all, c, fmt, f"generated by Shiftproof {ENGINE_VERSION} (https://telpe.ai/shiftproof/) from {c.sname} to {c.dname}")
    elif fmt in ("assessment", "cobol"):
        pass
    elif live:
        fmt, files = build_outputs(live, order, deps, c, dict(opts, output=fmt))
    if tables and fmt not in ("assessment", "cobol") and not to_abap:
        # tables first: everything else reads them
        head = f"generated by Shiftproof {ENGINE_VERSION} (https://telpe.ai/shiftproof/) from {c.sname} to {c.dname}"
        parts = [f"-- Tables for {c.dname}, {head}", "-- Run this file first: the views and queries read these tables.", ""]
        for it in tables:
            parts += [f"-- {it['name']}", it["target_sql"] + ";", ""]
        files.insert(0, {"path": f"shiftproof_tables_{c.dst}.sql", "content": "\n".join(parts)})
        order = [it["name"] for it in tables] + order
    if from_py or from_cobol or from_abap:
        for it in items:  # show placeholders as they were written
            if it.get("placeholders"):
                it["target_sql"] = (_restore_hostvars(it["target_sql"], it["placeholders"]) if (from_cobol or from_abap)
                                    else _restore_placeholders(it["target_sql"], it["placeholders"]))
    tested = covered(src, dst)
    for it in items:
        it["unverified"] = not tested
        it["status"] = _status(it)
    counts = {"error": 0, "warning": 0, "fixed": 0, "info": 0}
    for f in [f for it in items for f in it["findings"]] + batch_findings:
        counts[f["level"]] += 1
    result = {
        "engine": ENGINE_VERSION, "sqlglot": sqlglot.__version__,
        "source": src, "target": dst, "output": fmt, "outputs": allowed,
        "items": items, "order": order, "deps": deps, "batch_findings": batch_findings,
        "files": files, "counts": counts, "total_statements": total, "truncated": truncated,
        "route_note": None if tested or not items else c.f("route_unverified"),
    }
    if fmt == "assessment":
        md, csv = assessment(result, opts.get("lang") or "en")
        result["files"] = [{"path": "shiftproof_assessment.md", "content": md}, {"path": "shiftproof_assessment.csv", "content": csv}]
    elif fmt == "cobol":
        name = re.sub(r"[^\w.-]", "_", opts.get("filename") or "program.cbl")
        result["files"] = [{"path": name if "." in name else name + ".cbl",
                            "content": rebuild_cobol(text, cobol_meta, {it["index"]: it for it in items}, c)}] if cobol_meta["blocks"] else []
    for it in items:
        it.pop("flat_sql", None)
    return json.dumps(result)



# ---------------------------------------------------------------- whole projects

_CODE_FILE = re.compile(r"\.(sql|hql|py|cbl|cob|cpy|pco|sqb|bteq|btq|ddl|prc|pks|pkb|txt|abap|asddls|ddls|acds|astabldt)$", re.I)
_SAP_CONTEXT_FILE = re.compile(r"\.(tabl|dtel|ttyp)\.xml$|\.csv$", re.I)


def _numbers(items):
    """Readiness and effort for a list of items, the same rules as the assessment."""
    n = len(items) or 1
    st = [_status(it) for it in items]
    auto = sum(1 for x in st if x in ("clean", "fixed"))
    review = sum(1 for x in st if x in ("warning", "command", "unverified"))
    manual = sum(1 for x in st if x in ("error", "procedure"))
    hours = 0.0
    for it, x in zip(items, st):
        loc = it.get("loc") or (it["source"].count("\n") + 1)
        hours += EFFORT[x] + (0.5 * (loc // 20) if x == "procedure" else 0)
    return {"statements": len(items), "auto": auto, "review": review, "manual": manual,
            "readiness": round(100 * (auto + 0.5 * review) / n) if items else 100, "hours": round(hours, 1)}


# ---------------------------------------------------------------- executive summary
# What a director reads first: the verdict, the risk, the effort in days, what the risks mean for the
# business, and the plan. Built from the same numbers as the assessment, in plain words.

THEMES = [
    ("numbers", "Numbers and calculations", "Números e cálculos",
     "Totals, averages and rounding can come out different after the move.",
     "Totais, médias e arredondamentos podem sair diferentes depois da troca.",
     {"int_div", "int_div_literal", "div_to_typed", "decimal_default", "decimal_unbounded", "mysql_div_scale", "sum_div",
      "round_float", "db2_decimal", "tsql_float", "tsql_avg_int"}),
    ("text", "Text matching, ordering and grouping", "Comparação, ordem e agrupamento de texto",
     "Filters, groupings and sort orders on text can return different rows.",
     "Filtros, agrupamentos e ordenações em texto podem devolver linhas diferentes.",
     {"like_case", "like_case_warn", "collation_eq", "regexp_group", "db2_char", "nulls_order", "array_agg_order",
      "array_agg_order_multi", "substr_zero", "tsql_len", "tsql_plus_concat", "oracle_empty", "oracle_concat_null", "substr_negative",
      "substr_negative_expr", "instr_occurrence", "oracle_empty_target"}),
    ("types", "Dates, JSON and data types", "Datas, JSON e tipos de dado",
     "Dates, JSON and conversions behave differently: some queries can fail or return empty values.",
     "Datas, JSON e conversões se comportam diferente: algumas consultas podem falhar ou devolver vazio.",
     {"cast_json", "cast_strict_to_lenient", "cast_lenient_to_strict", "json_extract", "json_scalar", "map_subscript",
      "array_index", "datetime_pattern", "timezone", "datediff_version", "db2_days", "db2_duration", "td_date_int", "db2_cast_fn", "dow", "tsql_datediff", "tsql_datediff_day", "date_plus_int"}),
    ("functions", "Functions without a direct equivalent", "Funções sem equivalente direto",
     "Some functions were rewritten or do not exist on the new engine; an engineer confirms each one.",
     "Algumas funções foram reescritas ou não existem no banco novo; um engenheiro confere cada uma.",
     {"unknown_function", "passthrough_function", "rewritten_function", "approx", "explode_emulated", "ordinality", "tablesample"}),
    ("structure", "Objects and dependencies", "Objetos e dependências",
     "Names, duplicates and dependencies between objects that need a decision.",
     "Nomes, duplicados e dependências entre objetos que pedem uma decisão.",
     {"ctas", "dup_view", "catalog_prefix", "cycle", "not_portable", "db2_dummy", "db2_isolation", "oracle_dual", "oracle_outer_join", "rownum_limit", "rownum",
      "lateral_view", "insert_partition"}),
    ("procedural", "Procedures, scripts and programs", "Procedures, scripts e programas",
     "Procedural logic is rewritten by hand: it is where most of the effort goes.",
     "A lógica procedural é reescrita à mão: é onde vai a maior parte do esforço.",
     {"procedural", "bteq", "cobol_sqlcode", "cobol_precompiler", "cobol_cursor_clause", "cobol_host_vars", "cobol_into",
      "cobol_blocks", "py_dataframe", "py_catalog", "py_fstring", "py_nosql"}),
    ("unreadable", "Code the converter could not read", "Código que o conversor não conseguiu ler",
     "Outside the automatic part: rewritten or fixed by hand before anything else.",
     "Fica fora da parte automática: é reescrito ou corrigido à mão antes do resto.",
     {"parse_error", "unsupported", "py_syntax", "cobol_none"}),
]
HOURS_PER_DAY = 6


def _hours_by_status(items):
    out = {"auto": 0.0, "review": 0.0, "manual": 0.0}
    for it in items:
        x = _status(it)
        loc = it.get("loc") or (it["source"].count("\n") + 1)
        h = EFFORT[x] + (0.5 * (loc // 20) if x == "procedure" else 0)
        out["auto" if x in ("clean", "fixed") else "review" if x in ("warning", "command", "unverified") else "manual"] += h
    return {k: round(v, 1) for k, v in out.items()}


def _name(d):
    return "PySpark" if d == PYSPARK else "SAP ABAP" if d in SAP else LEGACY.get(d) or DIALECTS.get(d, d)


def executive(items, summary, per_file=None, inputs=None, src="", dst="", lang="en"):
    """The first page of the report: verdict, risk, effort, themes and plan. Plain data; the page and the
    Markdown lay it out."""
    pt = lang == "pt"
    W = (lambda en, ptx: ptx if pt else en)
    num = (lambda x: f"{x:g}".replace(".", ",") if pt else f"{x:g}")
    n = summary.get("statements") or 0
    ready, manual, hours = summary.get("readiness", 100), summary.get("manual", 0), summary.get("hours", 0.0)
    share_manual = manual / n if n else 0
    risk = "low" if ready >= 85 and share_manual < 0.02 else "medium" if ready >= 60 and share_manual < 0.15 else "high"
    days = math.ceil(hours / HOURS_PER_DAY * 2) / 2 if hours else 0
    split = _hours_by_status(items)
    themes = []
    for key, en, ptx, ien, ipt, codes in THEMES:
        # objects, not findings: "3 views to check" is what a manager can plan with
        check = sum(1 for it in items if any(f.get("code") in codes and f["level"] in ("warning", "error") for f in it["findings"])
                    or (key == "procedural" and it["kind"] == "procedure"))
        fixed = sum(1 for it in items if any(f.get("code") in codes and f["level"] == "fixed" for f in it["findings"]))
        if check or fixed:
            themes.append({"key": key, "label": W(en, ptx), "impact": W(ien, ipt), "check": check, "fixed": fixed})
    themes.sort(key=lambda x: (-x["check"], -x["fixed"]))
    files = len(per_file) if per_file is not None else summary.get("files", 0)
    heavy = [f for f in (per_file or []) if f.get("status") in ("error", "procedure")]
    risk_word = {"low": W("low", "baixo"), "medium": W("medium", "médio"), "high": W("high", "alto")}[risk]
    if n == 0:
        headline = W("No SQL statements were found in this project.", "Nenhum comando SQL foi encontrado neste projeto.")
    else:
        headline = W(
            f"{ready}% of the work from {src} to {dst} is done by Shiftproof. About {num(hours)} engineering hours "
            f"({num(days)} working days) remain" + (f", {num(split['manual'])} h of them in the {len(heavy)} file(s) that need manual work" if heavy else "")
            + ".",
            f"{ready}% do trabalho de {src} para {dst} é feito pelo Shiftproof. Restam cerca de {num(hours)} horas de engenharia "
            f"({num(days)} dias úteis)" + (f", {num(split['manual'])} h delas nos {len(heavy)} arquivo(s) que precisam de trabalho manual" if heavy else "")
            + ".")
    why = {
        "low": W("Almost everything converts with no or light checking; the remaining work is review.",
                 "Quase tudo converte sem conferência ou com conferência leve; o que sobra é revisão."),
        "medium": W("Most of the code converts, but a part changes behaviour or needs rewriting: plan review time and prove parity before cut-over.",
                    "A maior parte converte, mas uma parte muda de comportamento ou precisa ser reescrita: reserve tempo de revisão e prove a paridade antes da virada."),
        "high": W("A large share needs manual work or could not be read: treat it as a project with its own plan, starting with the hardest files.",
                  "Uma parte grande precisa de trabalho manual ou não pôde ser lida: trate como um projeto com plano próprio, começando pelos arquivos mais difíceis."),
    }[risk]
    ins = len(inputs or [])
    phases = [
        {"name": W("Review the converted code", "Revisar o código convertido"),
         "detail": W(f"{summary.get('auto', 0)} statement(s) converted automatically and {summary.get('review', 0)} to check.",
                     f"{summary.get('auto', 0)} comando(s) convertidos automaticamente e {summary.get('review', 0)} a conferir."),
         "hours": round(split["auto"] + split["review"], 1)},
        {"name": W("Rewrite what needs manual work", "Reescrever o que precisa de trabalho manual"),
         "detail": W(f"{manual} statement(s): procedures, unreadable code and constructs with no equivalent.",
                     f"{manual} comando(s): procedures, código ilegível e construções sem equivalente."),
         "hours": split["manual"]},
        {"name": W("Copy the data", "Copiar os dados"),
         "detail": W(f"{ins} source table(s), with the generated copy kit. Time depends on data volume.",
                     f"{ins} tabela(s) de origem, com o kit de cópia gerado. O tempo depende do volume de dados."),
         "hours": None},
        {"name": W("Prove parity", "Provar a paridade"),
         "detail": W("Run the parity checks on both engines: row counts, distinct values and sums must match for every object.",
                     "Rodar as checagens de paridade nos dois bancos: contagens, valores distintos e somas têm que bater em cada objeto."),
         "hours": None},
        {"name": W("Cut over", "Virar a chave"),
         "detail": W("Point reports and jobs to the new engine once every object is verified; keep the old one read-only for a while.",
                     "Apontar relatórios e jobs para o banco novo quando todos os objetos estiverem verificados; manter o antigo só leitura por um tempo."),
         "hours": None},
    ]
    if not manual:
        phases.pop(1)
    return {"risk": risk, "risk_label": risk_word, "why": why, "headline": headline, "days": days, "hours_split": split,
            "themes": themes, "phases": phases, "files": files}


def _executive_md(ex, lang):
    pt = lang == "pt"
    W = (lambda en, ptx: ptx if pt else en)
    L = [f"## {W('Executive summary', 'Resumo executivo')}", "", f"**{ex['headline']}**", "", ex["why"], ""]
    if ex["themes"]:
        L += [f"### {W('Where the risk is', 'Onde está o risco')}", "",
              f"| {W('Area', 'Área')} | {W('To check', 'A conferir')} | {W('Fixed automatically', 'Corrigido automaticamente')} | {W('What it means', 'O que significa')} |",
              "|---|---:|---:|---|"]
        L += [f"| {t['label']} | {t['check']} | {t['fixed']} | {t['impact']} |" for t in ex["themes"]] + [""]
    L += [f"### {W('Plan', 'Plano')}", ""]
    for i, ph in enumerate(ex["phases"], 1):
        h = f"{ph['hours']:g}".replace(".", ",") if pt and ph["hours"] is not None else f"{ph['hours']:g}" if ph["hours"] is not None else ""
        L.append(f"{i}. **{ph['name']}**" + (f" ({h} h)" if h else "") + f": {ph['detail']}")
    return L + [""]


def _join_sources(files, src):
    if src == "abap":
        return "\n".join(f"*@@shiftproof-file {f.get('path') or 'file'}\n{f['text']}" for f in files)
    if src in (PYSPARK, "cobol"):
        return "\n\n".join(f["text"] for f in files)
    return "\n\n".join(f["text"].strip().rstrip(";") + ";" for f in files if f["text"].strip())


def convert_project(files_json, options_json="{}"):
    """A whole codebase at once. files_json: [{"path", "text"}]. Every file is converted on its own and keeps
    its place in the folder tree; the chosen output, the parity checks, the report and the assessment are built
    over all files together, so dependencies between files are respected."""
    files = [f for f in json.loads(files_json or "[]") if isinstance(f, dict) and f.get("text") is not None]
    if is_dbt(files):
        return convert_dbt(files_json, options_json)
    opts = json.loads(options_json or "{}")
    opts.pop("limit", None)
    lang = opts.get("lang") or "en"
    src = opts["source"] = _engine_name(opts.get("source") or "athena", "source")
    if src == "abap":
        ctx = [f for f in files if _SAP_CONTEXT_FILE.search(str(f.get("path") or ""))]
        opts["sap_context"] = (opts.get("sap_context") or "") + "\n" + "\n".join(f["text"] for f in ctx)
    files = [f for f in files if _CODE_FILE.search(str(f.get("path") or "file.sql"))]
    per_fmt = "cobol" if src == "cobol" else "sql"
    out, per_file = [], []
    for f in files:
        path = str(f.get("path") or "file.sql").lstrip("/").replace("\\", "/")
        r = json.loads(convert(f["text"], json.dumps(dict(opts, output=per_fmt, filename=path.split("/")[-1]))))
        nums = _numbers(r["items"])
        worst = "clean"
        for lv in ("error", "warning", "fixed"):
            if r["counts"].get(lv):
                worst = lv
                break
        if any(it["kind"] == "procedure" for it in r["items"]):
            worst = "procedure" if worst != "error" else worst
        if worst in ("clean", "fixed") and any(it["status"] == "unverified" for it in r["items"]):
            worst = "unverified"
        # what needs a person, per file, for the report (the PDF lists it under each file)
        todo = [{"name": it["name"], "line": it.get("line"), "level": f["level"], "en": f["en"], "pt": f["pt"]}
                for it in r["items"] for f in it["findings"] if f["level"] in ("error", "warning")]
        per_file.append({"path": path, "counts": r["counts"], "status": worst, "findings": todo, **nums})
        if r["files"]:
            body = "\n".join(x["content"] for x in r["files"]) if per_fmt == "sql" else r["files"][0]["content"]
            name = path if src == "cobol" else re.sub(r"\.(py|bteq|btq|ddl|prc|pks|pkb|txt|abap|asddls|ddls|acds|astabldt)$", "", path, flags=re.I)
            if src != "cobol" and not name.lower().endswith(".sql"):
                name += ".sql"
            out.append({"path": "converted/" + name, "content": body})
    whole = _join_sources(files, src)
    chosen = json.loads(convert(whole, json.dumps(dict(opts, filename="project"))))
    for f in chosen["files"]:
        if chosen["output"] not in ("cobol",):
            out.append({"path": "output/" + f["path"], "content": f["content"]})
    if "parity" in chosen["outputs"] and chosen["output"] != "parity":
        par = json.loads(convert(whole, json.dumps(dict(opts, output="parity"))))
        out += [x for x in par["files"] if not x["path"].startswith("shiftproof_tables_")]
    md, csv = assessment(chosen, lang)
    out.append({"path": "shiftproof_assessment.md", "content": md})
    out.append({"path": "shiftproof_assessment.csv", "content": csv})
    out.append({"path": "shiftproof_report.md", "content": report_markdown(chosen, lang)})
    summary = dict(_numbers(chosen["items"]), files=len(files), counts=chosen["counts"])
    defined = {it["name"].lower() for it in chosen["items"]}
    inputs = list(dict.fromkeys(d for it in chosen["items"] for d in (it.get("deps") or []) if d.lower() not in defined))
    order = {"error": 0, "procedure": 1, "warning": 2, "unverified": 3, "fixed": 4, "clean": 5}
    per_file.sort(key=lambda x: (order.get(x["status"], 5), -x["hours"], x["path"]))
    ex = executive(chosen["items"], summary, per_file, inputs, _name(chosen["source"]), _name(chosen["target"]), lang)
    return json.dumps({"engine": ENGINE_VERSION, "source": chosen["source"], "target": chosen["target"], "executive": ex,
                       "output": chosen["output"], "outputs": chosen["outputs"], "summary": summary, "route_note": chosen["route_note"],
                       "per_file": per_file, "files": out, "items": chosen["items"], "inputs": inputs,
                       "batch_findings": chosen["batch_findings"], "counts": chosen["counts"]})

# ---------------------------------------------------------------- dbt projects (models and macros with Jinja)
# dbt SQL is a template, not SQL: the Jinja is masked before conversion and put back after it.
#   {{ expr }}   -> __jinja_N__  (a name: works where a table, a column or a value goes, also inside quotes)
#   {% tag %}    -> /* __jinja_N__ */  (a comment: sqlglot keeps comments where they were)
#   {# note #}   -> /* __jinja_N__ */
# After conversion every placeholder must come back exactly once and in the same order; if not, the file is
# kept as it was and marked for a person. Nothing is guessed.

_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
_PH = "__jinja_{}__"

DBT_ADAPTERS = {
    "athena": "athena", "presto": "trino", "trino": "trino", "spark": "spark", "databricks": "databricks",
    "hive": "spark", "bigquery": "bigquery", "snowflake": "snowflake", "redshift": "redshift",
    "postgres": "postgres", "mysql": "mysql", "tsql": "sqlserver", "oracle": "oracle", "duckdb": "duckdb",
    "clickhouse": "clickhouse", "sqlite": "sqlite", "teradata": "teradata",
}


_LOOP = re.compile(r"\{%-?\s*(for|endfor)\b.*?%\}", re.S)


def _loops(text):
    """Spans of whole {% for %}...{% endfor %} blocks (outermost), nested ones included."""
    spans, depth, start = [], 0, 0
    for m in _LOOP.finditer(text):
        if m.group(1) == "for":
            if depth == 0:
                start = m.start()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                spans.append((start, m.end()))
    return spans


def _mask(text):
    """(masked, tags). A whole {% for %} loop becomes one name: the SQL it repeats is kept as written."""
    tags, parts, i = [], [], 0
    for a, b in _loops(text):
        parts.append((text[i:a], False))
        parts.append((text[a:b], True))
        i = b
    parts.append((text[i:], False))

    def sub(m):
        tags.append(m.group(0))
        k = len(tags) - 1
        return _PH.format(k) if m.group(0).startswith("{{") else f"/* {_PH.format(k)} */"
    out = []
    for chunk, loop in parts:
        if loop:
            tags.append(chunk)
            out.append(_PH.format(len(tags) - 1))
        else:
            out.append(_JINJA.sub(sub, chunk))
    return "".join(out), tags


def _is_expr(tag):
    return tag.startswith("{{") or bool(_LOOP.match(tag))


def _unmask(text, tags):
    """Back to Jinja. None when the template would change meaning: a control tag ({% if %}) went missing,
    was doubled or moved past another one, or an expression ({{ }}) left the block it was in."""
    ctrl = [k for k, t in enumerate(tags) if not _is_expr(t)]
    # the block each placeholder sits in = how many control tags come before it in the input
    seg = {}
    n = 0
    for k, t in enumerate(tags):
        if _is_expr(t):
            seg[k] = n
        else:
            n += 1
    pos = {}
    for k in range(len(tags)):
        found = [m.start() for m in re.finditer(re.escape(_PH.format(k)) + r"(?!\d)", text, flags=re.I)]
        if not found or (k in ctrl and len(found) != 1):
            return None
        pos[k] = found
    cpos = [pos[k][0] for k in ctrl]
    if cpos != sorted(cpos):
        return None
    for k, s0 in seg.items():
        if any(sum(1 for c in cpos if c < p) != s0 for p in pos[k]):
            return None
    for k in reversed(range(len(tags))):
        ph = re.escape(_PH.format(k))
        if _is_expr(tags[k]):
            # the name may come back quoted by the target ("__jinja_0__", `__jinja_0__`, [__jinja_0__])
            text = re.sub(r'(["`\[])?' + ph + r'(?!\d)(["`\]])?', lambda m, t=tags[k]: t, text, flags=re.I)
        else:
            text = re.sub(r"/\*\s*" + ph + r"\s*\*/", lambda m, t=tags[k]: t, text, flags=re.I)
    return text


def _split_header(text):
    """Leading Jinja (config, set, docs, comments) stays as written above the converted query."""
    i, n = 0, len(text)
    while True:
        j = i
        while j < n and text[j].isspace():
            j += 1
        if text.startswith("--", j):
            e = text.find("\n", j)
            i = n if e < 0 else e + 1
            continue
        m = _JINJA.match(text, j)
        if not m:
            return text[:j], text[j:]
        i = m.end()
        tag = m.group(0)
        # {% set name %} ... {% endset %} is a block: its body is Jinja, not SQL
        if re.match(r"\{%-?\s*set\s+\w+\s*-?%\}$", tag):
            e = re.compile(r"\{%-?\s*endset\s*-?%\}").search(text, i)
            if e:
                i = e.end()


def _strip_trailing_semicolon(sql):
    return re.sub(r";\s*$", "", sql.rstrip())


def _dbt_findings(items, tags):
    out = []
    for it in items:
        for f in it["findings"]:
            if "Not a CREATE VIEW" in f["en"]:
                continue
            g = dict(f)
            for lang in ("en", "pt"):
                g[lang] = _unmask(g[lang], tags) or re.sub(r"__jinja_\d+__", "{{ … }}", g[lang])
            out.append(g)
    return out


def _dbt_model(path, text, opts):
    """One model: {content, items, findings, status, kept}."""
    name = re.sub(r"\W+", "_", path.rsplit("/", 1)[-1].rsplit(".", 1)[0]).strip("_") or "model"
    if not re.match(r"[A-Za-z_]", name):
        name = "m_" + name
    header, body = _split_header(text)
    masked, tags = _mask(body)
    query = _strip_trailing_semicolon(masked)
    keep = {"content": text, "items": [], "status": "manual", "kept": True, "name": name}
    if not re.match(r"\s*(/\*.*?\*/\s*)*\s*(with|select|\()", query, flags=re.I | re.S):
        # not a plain query (pure Jinja, or a statement dbt runs as is)
        lead = "There is no SELECT to convert here" if query.strip(" \n\t;") else "Only Jinja here, nothing to convert"
        keep["findings"] = [{"level": "info", "en": f"{lead}: kept as written.", "pt": "Nada em SQL para converter: mantido como está."}]
        keep["status"] = "clean"
        return keep
    r = json.loads(convert(f"CREATE VIEW {name} AS\n{query}", json.dumps(dict(opts, output="sql", limit=0))))
    items = [it for it in r["items"] if it["kind"] != "error"]
    if len(r["items"]) != 1 or not items or not items[0].get("select_sql"):
        err = (r["items"][0]["error"] if r["items"] and r["items"][0].get("error") else "") or "could not be read as one query"
        keep["findings"] = [{"level": "error",
                             "en": f"Kept as written: the Jinja here is too dynamic to convert safely ({_unmask(err, tags) or err}). Convert it by hand.",
                             "pt": f"Mantido como está: o Jinja aqui é dinâmico demais para converter com segurança ({_unmask(err, tags) or err}). Converta à mão."}]
        keep["items"] = r["items"]
        return keep
    it = items[0]
    out = _unmask(it["select_sql"], tags)
    if out is None:
        keep["findings"] = [{"level": "error",
                             "en": "Kept as written: after conversion the Jinja blocks would not sit where they were. Convert it by hand.",
                             "pt": "Mantido como está: depois da conversão os blocos Jinja não ficariam onde estavam. Converta à mão."}]
        keep["items"] = r["items"]
        return keep
    findings = _dbt_findings([it], tags)
    if any(_LOOP.match(t) for t in tags):
        findings.append({"level": "warning",
                         "en": "The SQL inside {% for %} loops was kept as written: convert it by hand if it uses functions of the old database.",
                         "pt": "O SQL dentro dos laços {% for %} foi mantido como está: converta à mão se ele usa funções do banco antigo."})
    if any(t.startswith("{%") and not _LOOP.match(t) for t in tags):
        findings.append({"level": "warning",
                         "en": "Jinja blocks ({% if %}) kept around the converted SQL: confirm each one still wraps the same lines.",
                         "pt": "Blocos Jinja ({% if %}) mantidos em volta do SQL convertido: confira se cada um ainda envolve as mesmas linhas."})
    content = (header if header.endswith("\n") or not header else header + "\n") + out + "\n"
    it = dict(it, findings=findings, name=name)
    return {"content": content, "items": [it], "findings": findings, "kept": False, "name": name}


_MACRO = re.compile(r"(\{%-?\s*macro\s+(\w+)\s*\(.*?\)\s*-?%\})(.*?)(\{%-?\s*endmacro\s*-?%\})", re.S)


def _dbt_macro_body(body, opts):
    """(new body or None, findings). SQL inside a macro: a whole query, or an expression."""
    masked, tags = _mask(body)
    core = masked.strip()
    if not re.sub(r"/\*\s*__jinja_\d+__\s*\*/|__jinja_\d+__|[\s,;()]", "", core):
        return None, []                       # Jinja only (return(), run_query, dispatch): nothing to do
    whole = re.match(r"(/\*.*?\*/\s*)*(with|select)\b", core, flags=re.I | re.S)
    sql = _strip_trailing_semicolon(core) if whole else f"SELECT\n{core}"
    r = json.loads(convert(f"CREATE VIEW shiftproof_macro AS\n{sql}", json.dumps(dict(opts, output="sql", limit=0))))
    if len(r["items"]) != 1 or r["items"][0]["kind"] == "error" or not r["items"][0].get("select_sql"):
        return None, [{"level": "warning", "en": "Kept as written: this macro body is not SQL that can be read on its own. Check it by hand.",
                       "pt": "Mantido como está: o corpo desta macro não é um SQL que dê para ler sozinho. Confira à mão."}]
    out = r["items"][0]["select_sql"]
    if not whole:
        out = re.sub(r"^SELECT\s*", "", out, count=1)
        out = "\n".join(l[2:] if l.startswith("  ") else l for l in out.split("\n"))
    back = _unmask(out, tags)
    if back is None:
        return None, [{"level": "warning", "en": "Kept as written: the Jinja inside this macro would move. Check it by hand.",
                       "pt": "Mantido como está: o Jinja dentro desta macro sairia do lugar. Confira à mão."}]
    lead = re.match(r"\s*", body).group(0)
    trail = body[len(body.rstrip()):]
    pad = lead.rsplit("\n", 1)[-1]          # keep the macro's own indentation on every line
    back = back.replace("\n", "\n" + pad)
    return lead + back + trail, _dbt_findings(r["items"], tags)


def _dbt_macros(text, opts, adapter, src_adapter):
    """A macros file: each macro's SQL converted in place. Returns (content, findings, counts).
    snowflake__x style macros belong to one database: they stay as they are, and when the new database has
    no version yet, one is added, converted from the old database's version."""
    findings, changed, added = [], 0, []
    names = [m.group(2) for m in _MACRO.finditer(text)]
    known = set(DBT_ADAPTERS.values())

    def sub(m):
        nonlocal changed
        open_tag, name, body, close = m.groups()
        if "adapter.dispatch" in body:
            findings.append({"level": "info", "name": name,
                             "en": f"`{name}` dispatches per database: check there is a `{adapter}__` or `default__` version.",
                             "pt": f"`{name}` escolhe a versão por banco: confira se existe uma versão `{adapter}__` ou `default__`."})
            return m.group(0)
        mm = re.match(r"([a-z]+)__(\w+)$", name)
        if mm and mm.group(1) in known:
            base = mm.group(2)
            if mm.group(1) == src_adapter and src_adapter != adapter and f"{adapter}__{base}" not in names:
                new, fs = _dbt_macro_body(body, opts)
                args = open_tag[open_tag.index("("):open_tag.rindex(")") + 1]
                if new is not None:
                    added.append(f"\n\n{{% macro {adapter}__{base}{args} %}}{new}{{% endmacro %}}")
                    findings.append({"level": "warning", "name": f"{adapter}__{base}",
                                     "en": f"Added `{adapter}__{base}`, converted from `{name}`: check it.",
                                     "pt": f"Criada `{adapter}__{base}`, convertida de `{name}`: confira."})
                    findings.extend(dict(f, name=f"{adapter}__{base}") for f in fs)
                else:
                    findings.append({"level": "warning", "name": name,
                                     "en": f"`{name}` is the {src_adapter} version of `{base}`: write `{adapter}__{base}` by hand.",
                                     "pt": f"`{name}` é a versão {src_adapter} de `{base}`: escreva `{adapter}__{base}` à mão."})
            return m.group(0)          # a version for one database is only used there: left as it is
        new, fs = _dbt_macro_body(body, opts)
        for f in fs:
            findings.append(dict(f, name=name))
        if new is None or new == body:
            return m.group(0)
        changed += 1
        return open_tag + new + close
    out = _MACRO.sub(sub, text)
    if added:
        out = out.rstrip("\n") + "".join(added) + "\n"
    return out, findings, {"macros": len(names) + len(added), "converted": changed + len(added)}


def _profiles_example(adapter, project):
    fields = {
        "snowflake": "account: <account>\n      user: <user>\n      password: \"{{ env_var('SNOWFLAKE_PASSWORD') }}\"\n      role: <role>\n      warehouse: <warehouse>\n      database: <database>\n      schema: <schema>",
        "databricks": "host: <workspace>.cloud.databricks.com\n      http_path: /sql/1.0/warehouses/<id>\n      token: \"{{ env_var('DATABRICKS_TOKEN') }}\"\n      catalog: <catalog>\n      schema: <schema>",
        "bigquery": "method: oauth\n      project: <project>\n      dataset: <dataset>",
        "athena": "region_name: <region>\n      s3_staging_dir: s3://<bucket>/<path>/\n      database: awsdatacatalog\n      schema: <schema>",
        "redshift": "host: <host>\n      user: <user>\n      password: \"{{ env_var('REDSHIFT_PASSWORD') }}\"\n      port: 5439\n      dbname: <db>\n      schema: <schema>",
        "postgres": "host: <host>\n      user: <user>\n      password: \"{{ env_var('PGPASSWORD') }}\"\n      port: 5432\n      dbname: <db>\n      schema: <schema>",
        "duckdb": "path: <file>.duckdb",
    }.get(adapter, "# see https://docs.getdbt.com/docs/core/connect-data-platform/about-core-connections")
    return (f"# profiles.yml example for the new database (install: pip install dbt-{adapter}).\n"
            f"# Keep secrets in environment variables, never in this file.\n"
            f"{project}:\n  target: {adapter}\n  outputs:\n    {adapter}:\n      type: {adapter}\n      {fields}\n")


def is_dbt(files):
    return any(f["path"].rsplit("/", 1)[-1] == "dbt_project.yml" for f in files)


def convert_dbt(files_json, options_json="{}"):
    """A whole dbt project: models and macros converted with their Jinja kept, every other file copied.
    Same result shape as convert_project, so the page shows it the same way."""
    files = [f for f in json.loads(files_json or "[]") if isinstance(f, dict) and f.get("text") is not None]
    opts = json.loads(options_json or "{}")
    opts.pop("limit", None)
    lang = opts.get("lang") or "en"
    src, dst = opts.get("source") or "snowflake", opts.get("target") or "databricks"
    if dst not in DIALECTS:
        dst = "databricks"
    adapter = DBT_ADAPTERS.get(dst, dst)
    proj = next((f for f in files if f["path"].rsplit("/", 1)[-1] == "dbt_project.yml"), None)
    root = proj["path"].rsplit("/", 1)[0] + "/" if proj and "/" in proj["path"] else ""
    pname = (re.search(r"^name:\s*['\"]?([\w-]+)", proj["text"], re.M).group(1) if proj and re.search(r"^name:\s*['\"]?([\w-]+)", proj["text"], re.M) else "my_project")
    out, per_file, models, all_items, batch = [], [], [], [], []
    for f in sorted(files, key=lambda x: x["path"]):
        path = str(f["path"]).lstrip("/").replace("\\", "/")
        rel = path[len(root):] if root and path.startswith(root) else path
        top = rel.split("/", 1)[0]
        is_sql = rel.lower().endswith(".sql")
        if is_sql and top in ("models", "snapshots", "analyses", "analysis", "tests"):
            m = _dbt_model(rel, f["text"], dict(opts, source=src, target=dst))
            fs = m.get("findings", [])
            items = m["items"]
            for it in items:
                it["name"] = m["name"]
            nums = _numbers(items) if items and not m["kept"] else {"statements": 1 if m["kept"] and m["status"] == "manual" else len(items),
                                                                    "auto": 0, "review": 0, "manual": 1 if m["status"] == "manual" else 0,
                                                                    "readiness": 0 if m["status"] == "manual" else 100,
                                                                    "hours": EFFORT["error"] if m["status"] == "manual" else 0.0}
            if m["kept"] and m["status"] == "clean":
                nums = {"statements": 0, "auto": 0, "review": 0, "manual": 0, "readiness": 100, "hours": 0.0}
            lv = {x["level"] for x in fs}
            status = "error" if "error" in lv else "warning" if "warning" in lv else "unverified" if any(it.get("unverified") for it in items) \
                else "fixed" if "fixed" in lv else "clean"
            todo = [{"name": m["name"], "line": None, "level": x["level"], "en": x["en"], "pt": x["pt"]} for x in fs if x["level"] in ("error", "warning")]
            counts = {k: sum(1 for x in fs if x["level"] == k) for k in ("error", "warning", "fixed", "info")}
            per_file.append({"path": path, "kind": "model", "counts": counts, "status": status, "findings": todo, **nums})
            out.append({"path": "converted/" + path, "content": m["content"]})
            if not m["kept"] and top == "models":
                models.append((m["name"], m["items"][0]))
            if m["kept"] and m["status"] == "manual":
                all_items.append({"name": m["name"], "kind": "error", "findings": [dict(x) for x in fs], "source": f["text"], "loc": f["text"].count("\n") + 1})
            else:
                all_items += [dict(it, findings=fs) for it in items]
        elif is_sql and top == "macros":
            content, fs, cnt = _dbt_macros(f["text"], dict(opts, source=src, target=dst), adapter, DBT_ADAPTERS.get(src, src))
            lv = {x["level"] for x in fs}
            status = "error" if "error" in lv else "warning" if "warning" in lv else "clean" if covered(src, dst) else "unverified"
            todo = [{"name": x.get("name", ""), "line": None, "level": x["level"], "en": x["en"], "pt": x["pt"]} for x in fs if x["level"] in ("error", "warning")]
            review = sum(1 for x in fs if x["level"] == "warning")
            counts = {k: sum(1 for x in fs if x["level"] == k) for k in ("error", "warning", "fixed", "info")}
            per_file.append({"path": path, "kind": "macro", "counts": counts, "status": status, "findings": todo,
                             "statements": cnt["macros"], "auto": cnt["macros"] - review, "review": review, "manual": 0,
                             "readiness": round(100 * (cnt["macros"] - 0.5 * review) / cnt["macros"]) if cnt["macros"] else 100,
                             "hours": round(review * EFFORT["warning"], 1)})
            out.append({"path": "converted/" + path, "content": content})
            batch += [dict(x, en=f"{path}: " + x["en"], pt=f"{path}: " + x["pt"]) for x in fs if x["level"] == "info"]
        else:
            out.append({"path": "converted/" + path, "content": f["text"]})   # yml, csv seeds, docs: copied
    # parity checks: one per model, by the model's name (dbt builds it as a view or table with that name)
    if models:
        c = Ctx(PARSE_AS.get(src, "spark" if src == PYSPARK else src), dst)
        if src == PYSPARK:
            c.sname = "PySpark (Spark SQL)"
        par_items = []
        for name, it in models:
            masked = re.sub(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", "x", it["select_sql"], flags=re.S)
            par_items.append(dict(it, name=name, kind="view", select_sql=masked))
        head = f"generated by Shiftproof {ENGINE_VERSION} (https://telpe.ai/shiftproof/) from {c.sname} to {c.dname} for the dbt project {pname}"
        out.append({"path": "shiftproof_checks.sql", "content": parity_checks(par_items, [n for n, _ in models], c, head)})
    out.append({"path": "shiftproof_profiles_example.yml", "content": _profiles_example(adapter, pname)})
    summary_items = [it for it in all_items]
    nums = _numbers(summary_items) if summary_items else {"statements": 0, "auto": 0, "review": 0, "manual": 0, "readiness": 100, "hours": 0.0}
    nums["hours"] = round(sum(p["hours"] for p in per_file), 1)
    counts = {k: sum(p["counts"].get(k, 0) for p in per_file) for k in ("error", "warning", "fixed", "info")}
    report = _dbt_report(per_file, pname, src, dst, adapter, nums, lang)
    out.append({"path": "shiftproof_report.md", "content": report})
    order = {"error": 0, "procedure": 1, "warning": 2, "unverified": 3, "fixed": 4, "clean": 5}
    per_file.sort(key=lambda x: (order.get(x["status"], 5), -x["hours"], x["path"]))
    inputs = _dbt_inputs(files, models, all_items)
    summary = dict(nums, files=len(per_file), counts=counts, models=sum(1 for p in per_file if p["kind"] == "model"),
                   macros=sum(p["statements"] for p in per_file if p["kind"] == "macro"))
    ex = executive(all_items, summary, per_file, inputs, DIALECTS.get(src, src), DIALECTS.get(dst, dst), lang)
    return json.dumps({"engine": ENGINE_VERSION, "source": src, "target": dst, "output": "dbt_project", "outputs": ["dbt_project"], "executive": ex,
                       "dbt": {"project": pname, "adapter": adapter}, "summary": summary, "per_file": per_file, "files": out, "inputs": inputs,
                       "items": all_items, "batch_findings": batch, "counts": counts})


_SOURCE = re.compile(r"""source\(\s*['"]([\w-]+)['"]\s*,\s*['"]([\w-]+)['"]\s*\)""")


def _dbt_inputs(files, models, items):
    """Tables the project reads and does not build: every source(), with the schema its YAML gives it,
    plus tables named directly in the SQL."""
    schema = {}
    for f in files:
        if not f["path"].endswith((".yml", ".yaml")) or "sources:" not in f["text"]:
            continue
        cur = None
        for line in f["text"].split("\n"):
            m = re.match(r"\s*-\s*name:\s*['\"]?([\w-]+)", line)
            if m and len(line) - len(line.lstrip()) <= 4:
                cur = m.group(1)
            m = re.match(r"\s+schema:\s*['\"]?([\w-]+)", line)
            if m and cur and len(line) - len(line.lstrip()) <= 6:
                schema[cur] = m.group(1)
    out = []
    for f in files:
        if f["path"].lower().endswith(".sql"):
            for a, b in _SOURCE.findall(f["text"]):
                out.append(f"{schema.get(a, a)}.{b}")
    built = {n.lower() for n, _ in models} | {it["name"].lower() for it in items}
    for it in items:
        for d in it.get("deps") or []:
            if "__jinja_" not in d and d.lower() not in built:
                out.append(d)
    return list(dict.fromkeys(out))


def _dbt_report(per_file, pname, src, dst, adapter, nums, lang):
    pt = lang == "pt"
    sname, dname = LEGACY.get(src) or DIALECTS.get(src, src), DIALECTS.get(dst, dst)
    L = [f"# {'Migração do projeto dbt' if pt else 'dbt project migration'} `{pname}`: {sname} → {dname}", ""]
    m = sum(1 for p in per_file if p["kind"] == "model")
    mm = sum(p["statements"] for p in per_file if p["kind"] == "macro")
    L.append((f"{m} modelos, {mm} macros. Pronto para migrar: {nums['readiness']}%. Revisão estimada: {nums['hours']} h."
              if pt else f"{m} models, {mm} macros. Ready to migrate: {nums['readiness']}%. Estimated review: {nums['hours']} h."))
    L += ["", "## " + ("Antes de rodar" if pt else "Before you run it"), "",
          (f"1. Instale `dbt-{adapter}` e use o `shiftproof_profiles_example.yml` como base do seu `profiles.yml`." if pt
           else f"1. Install `dbt-{adapter}` and start your `profiles.yml` from `shiftproof_profiles_example.yml`."),
          ("2. Pacotes (`packages.yml`): confira se cada um suporta o banco novo e rode `dbt deps`." if pt
           else "2. Packages (`packages.yml`): check each one supports the new database, then run `dbt deps`."),
          ("3. `dbt build`, e depois `cli.py verify` com o `shiftproof_checks.sql` nos dois bancos." if pt
           else "3. `dbt build`, then `cli.py verify` with `shiftproof_checks.sql` on both databases."), ""]
    todo = [p for p in per_file if p["findings"]]
    if todo:
        L += ["## " + ("O que precisa de uma pessoa" if pt else "What needs a person"), ""]
        for p in todo:
            L.append(f"### `{p['path']}`")
            for f in p["findings"]:
                word = {"warning": ("check", "conferir"), "error": ("error", "erro")}[f["level"]][1 if pt else 0]
                L.append(f"- **{word}**"
                         f"{' `' + f['name'] + '`' if f.get('name') else ''}: {f['pt' if pt else 'en']}")
            L.append("")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- data copy kit (Pro)
# The last step of a migration: the tables the code reads have to exist on the new database. The kit writes,
# per table, the native bulk route (unload to Parquet in cloud storage, then load) where both engines have
# one, and the command-line copy (cli.py copy) for every other pair. Nothing here touches data.

def _qt(name, dialect):
    try:
        return exp.to_table(name).sql(dialect)
    except Exception:
        return name


def _slash(loc):
    return loc if loc.endswith("/") else loc + "/"


def _folder(name):
    return re.sub(r"\W+", "_", name).strip("_").lower() or "table"


def _unload(src, t, loc):
    q, f = _qt(t, src), _folder(t)
    if src == "snowflake":
        where = f"@{loc[1:]}{f}/" if loc.startswith("@") else f"'{loc}{f}/'"
        integ = "" if loc.startswith("@") else "\n  STORAGE_INTEGRATION = shiftproof_integration  -- your storage integration"
        return f"COPY INTO {where}\n  FROM {q}{integ}\n  FILE_FORMAT = (TYPE = PARQUET)\n  HEADER = TRUE\n  OVERWRITE = TRUE;"
    if src == "redshift":
        return f"UNLOAD ('SELECT * FROM {q}')\n  TO '{loc}{f}/'\n  IAM_ROLE 'arn:aws:iam::<account>:role/<role>'\n  FORMAT AS PARQUET\n  ALLOWOVERWRITE;"
    if src == "bigquery":
        return f"EXPORT DATA OPTIONS (uri = '{loc}{f}/*.parquet', format = 'PARQUET', overwrite = true) AS\nSELECT * FROM {q};"
    if src == "athena":
        return f"UNLOAD (SELECT * FROM {q})\n  TO '{loc}{f}/'\n  WITH (format = 'PARQUET');  -- the folder must be empty"
    if src in ("databricks", "spark", "hive"):
        return f"INSERT OVERWRITE DIRECTORY '{loc}{f}/'\n  USING PARQUET\nSELECT * FROM {q};"
    if src == "duckdb":
        return f"COPY (SELECT * FROM {q}) TO '{loc}{f}/data.parquet' (FORMAT PARQUET);"
    if src == "clickhouse":
        return f"INSERT INTO FUNCTION s3('{loc}{f}/data.parquet', 'Parquet')\nSELECT * FROM {q};"
    return None


def _load(dst, t, loc):
    q, f = _qt(t, dst), _folder(t)
    schema = t.rsplit(".", 1)[0] if "." in t else None
    pre = f"CREATE SCHEMA IF NOT EXISTS {_qt(schema, dst)};\n" if schema and dst not in ("bigquery", "clickhouse") else ""
    if dst == "databricks":
        return (f"{pre}CREATE TABLE IF NOT EXISTS {q};\nCOPY INTO {q}\n  FROM '{loc}{f}/'\n  FILEFORMAT = PARQUET\n"
                f"  FORMAT_OPTIONS ('mergeSchema' = 'true')\n  COPY_OPTIONS ('mergeSchema' = 'true');")
    if dst in ("spark", "hive"):
        return f"{pre}CREATE TABLE IF NOT EXISTS {q}\n  USING PARQUET\n  AS SELECT * FROM parquet.`{loc}{f}/`;"
    if dst == "snowflake":
        st = f"@{loc[1:]}{f}/" if loc.startswith("@") else f"@shiftproof_stage/{f}/"
        return (f"{pre}CREATE TABLE IF NOT EXISTS {q} USING TEMPLATE (\n  SELECT ARRAY_AGG(OBJECT_CONSTRUCT(*))\n"
                f"  FROM TABLE(INFER_SCHEMA(LOCATION => '{st}', FILE_FORMAT => 'shiftproof_parquet')));\n"
                f"COPY INTO {q}\n  FROM {st}\n  FILE_FORMAT = (FORMAT_NAME = 'shiftproof_parquet')\n  MATCH_BY_COLUMN_NAME = CASE_INSENSITIVE;")
    if dst == "bigquery":
        return f"LOAD DATA OVERWRITE {q}\n  FROM FILES (format = 'PARQUET', uris = ['{loc}{f}/*']);"
    if dst == "duckdb":
        return f"{pre}CREATE TABLE {q} AS\nSELECT * FROM read_parquet('{loc}{f}/*.parquet');"
    if dst == "clickhouse":
        return f"CREATE TABLE {q} ENGINE = MergeTree ORDER BY tuple() AS\nSELECT * FROM s3('{loc}{f}/*.parquet', 'Parquet');"
    return None


KIT_WORDS = {
    "en": {"title": "Copy the data", "tables": "{n} table(s) the code reads and does not create",
           "native": "Native bulk route: unload to Parquet in `{loc}`, then load. Fastest for big tables.",
           "s1": "1. Run `01_unload_{src}.sql` on {sname}.", "s2": "2. Run `02_load_{dst}.sql` on {dname}.",
           "generic": "Direct copy from your machine (any pair of databases, best up to a few million rows per table):",
           "check": "Then prove it: `python cli.py verify` with `shiftproof_checks.sql`. The copy itself already compares the row counts.",
           "edit": "Edit `tables.txt` to add or remove tables. Placeholders in angle brackets (<role>) are yours to fill.",
           "snow": "Snowflake reads files through a stage: create it once with `CREATE STAGE shiftproof_stage URL = '{loc}' STORAGE_INTEGRATION = <integration>;` and `CREATE FILE FORMAT shiftproof_parquet TYPE = PARQUET;`."},
    "pt": {"title": "Copiar os dados", "tables": "{n} tabela(s) que o código lê e não cria",
           "native": "Rota nativa em lote: descarrega em Parquet em `{loc}` e depois carrega. A mais rápida para tabelas grandes.",
           "s1": "1. Rode o `01_unload_{src}.sql` no {sname}.", "s2": "2. Rode o `02_load_{dst}.sql` no {dname}.",
           "generic": "Cópia direta da sua máquina (qualquer par de bancos, ideal até alguns milhões de linhas por tabela):",
           "check": "Depois, prove: `python cli.py verify` com o `shiftproof_checks.sql`. A cópia já compara o total de linhas.",
           "edit": "Edite o `tables.txt` para incluir ou tirar tabelas. O que está entre <> (como <role>) é seu para preencher.",
           "snow": "O Snowflake lê arquivos por um stage: crie uma vez com `CREATE STAGE shiftproof_stage URL = '{loc}' STORAGE_INTEGRATION = <integration>;` e `CREATE FILE FORMAT shiftproof_parquet TYPE = PARQUET;`."},
}


def copy_kit(tables_json, options_json="{}"):
    """[table names] -> files of the copy kit under copy/ (JSON list of {path, content})."""
    tables = [t for t in json.loads(tables_json or "[]") if isinstance(t, str) and t.strip()]
    tables = list(dict.fromkeys(t.strip() for t in tables))
    opts = json.loads(options_json or "{}")
    src, dst = opts.get("source") or "snowflake", opts.get("target") or "databricks"
    src = "spark" if src == PYSPARK else src
    dst = "spark" if dst == PYSPARK else dst
    loc = _slash(opts.get("stage") or ("gs://<bucket>/shiftproof/" if "bigquery" in (src, dst) else "s3://<bucket>/shiftproof/"))
    w = KIT_WORDS["pt" if opts.get("lang") == "pt" else "en"]
    sname, dname = LEGACY.get(src) or DIALECTS.get(src, src), DIALECTS.get(dst, dst)
    head = f"-- {{}} generated by Shiftproof {ENGINE_VERSION} (https://telpe.ai/shiftproof/): {sname} -> {dname}\n-- {w['edit']}\n\n"
    files = [{"path": "copy/tables.txt", "content": "\n".join(tables) + "\n"}]
    unl = [_unload(src, t, loc) for t in tables]
    lod = [_load(dst, t, loc) for t in tables]
    native = bool(tables) and all(unl) and all(lod)
    if native:
        files.append({"path": f"copy/01_unload_{src}.sql", "content": head.format("Unload") + "\n\n".join(unl) + "\n"})
        pre = ""
        if dst == "snowflake" and not loc.startswith("@"):
            pre = (f"CREATE STAGE IF NOT EXISTS shiftproof_stage\n  URL = '{loc}'\n  STORAGE_INTEGRATION = shiftproof_integration;  -- your storage integration\n"
                   "CREATE FILE FORMAT IF NOT EXISTS shiftproof_parquet TYPE = PARQUET;\n\n")
        elif dst == "snowflake":
            pre = "CREATE FILE FORMAT IF NOT EXISTS shiftproof_parquet TYPE = PARQUET;\n\n"
        seen, body = set(), []
        for block in lod:   # each schema is created once, above its first table
            lines = [ln for ln in block.split("\n") if not (ln.startswith("CREATE SCHEMA") and ln in seen)]
            seen.update(ln for ln in lines if ln.startswith("CREATE SCHEMA"))
            body.append("\n".join(lines))
        files.append({"path": f"copy/02_load_{dst}.sql", "content": head.format("Load") + pre + "\n\n".join(body) + "\n"})
    cmd = (f"python cli.py copy --from {opts.get('source') or src} --to {dst} --tables copy/tables.txt \\\n"
           f"  --source-url '<{src} connection>' --target-url '<{dst} connection>'")
    L = [f"# {w['title']}: {sname} → {dname}", "", w["tables"].format(n=len(tables)), ""]
    L += [f"- `{t}`" for t in tables[:500]] + [""]
    if native:
        L += [w["native"].format(loc=loc), "", w["s1"].format(src=src, sname=sname), w["s2"].format(dst=dst, dname=dname), ""]
    L += [w["generic"], "", "```bash", "export SHIFTPROOF_LICENSE=...   # Pro", cmd, "```", "", w["check"], ""]
    files.append({"path": "copy/README.md", "content": "\n".join(L)})
    return json.dumps({"native": native, "tables": tables, "stage": loc, "files": files})


def meta():
    return json.dumps({"dialects": DIALECTS, "legacy": LEGACY, "sap": SAP, "targets_extra": TARGETS_EXTRA, "outputs": OUTPUTS,
                       "outputs_for": {d: outputs_for(d) for d in DIALECTS}, "engine": ENGINE_VERSION})

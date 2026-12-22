"""Shiftproof engine: move SQL between data engines (Athena, Spark, Databricks, Snowflake, BigQuery, ...)
and write the fingerprints that compare both sides.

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

ENGINE_VERSION = "0.0.1-beta"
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
IN_CI = LIVE | {"tsql", "oracle"}  # these two run only the review's cases (tests/test_review_live.py)
EXPERIMENTAL = {"cobol", "abap"}


def covered(src, dst):
    """Does this route have rules tested end to end? Without them nothing is called clean."""
    if src in EXPERIMENTAL or dst in EXPERIMENTAL:
        return False
    a, b = ("spark" if x == PYSPARK else fam(x) for x in (src, dst))
    live = {fam(x) for x in LIVE}
    return a == b or (a in live and b in live) or any((fam(x), fam(y)) == (a, b) for x, y in FIXTURES)


def level(src, dst):
    """What we can promise on this route: verified (rules, a fixture and both real engines in CI), beta or experimental."""
    if not covered(src, dst):
        return "experimental"
    return "verified" if (src, dst) in FIXTURES and {src, dst} <= IN_CI else "beta"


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
unix_timestamp upper url_decode url_encode user uuid variant_explode variant_explode_outer var_pop var_samp variance version weekday weekofyear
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
    "full_join": ("error", "FULL JOIN: {dst} does not have it. This query groups, counts or limits the joined rows, so it cannot be split in two joins safely. Put the FULL JOIN in a subquery by hand (LEFT JOIN, UNION ALL, the rows only on the right).",
                  "FULL JOIN: {dst} não tem. Esta consulta agrupa, conta ou limita as linhas do join, então não dá para dividir em dois joins com segurança. Ponha o FULL JOIN numa subconsulta à mão (LEFT JOIN, UNION ALL, as linhas só da direita)."),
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
    "avg_scale": ("warning", "{expr}: if the column is DECIMAL, {src} and {dst} keep a different number of decimals in the average (Trino and Athena keep the column's own, Spark 4 more, PostgreSQL and DuckDB all of them). CAST the column to DOUBLE on both sides, or ROUND, if the digits must match.",
                  "{expr}: se a coluna for DECIMAL, {src} e {dst} guardam quantidades diferentes de casas na média (Trino e Athena guardam as da coluna, Spark 4 a mais, PostgreSQL e DuckDB todas). Faça CAST da coluna para DOUBLE nos dois lados, ou ROUND, se os dígitos precisam bater."),
    "div_scale": ("warning", "Division {expr}: if the values are DECIMAL, {src} and {dst} keep a different number of decimals in the result. CAST one side to DOUBLE on both engines, or ROUND, if the digits must match.",
                  "Divisão {expr}: se os valores forem DECIMAL, {src} e {dst} guardam quantidades diferentes de casas no resultado. Faça CAST de um lado para DOUBLE nos dois bancos, ou ROUND, se os dígitos precisam bater."),
    "div_zero": ("warning", "Division {expr}: when the divisor is 0, {src} gives infinity or NaN; {dst} gives another value or stops with an error. Use NULLIF(divisor, 0) if it can be 0.",
                 "Divisão {expr}: quando o divisor é 0, {src} devolve infinito ou NaN; {dst} devolve outro valor ou para com erro. Use NULLIF(divisor, 0) se ele puder ser 0."),
    "div_null": ("fixed", "Division {expr}: {src} gives NULL when the divisor is 0; {dst} stops with an error in ANSI mode. NULLIF(divisor, 0) keeps the NULL.",
                 "Divisão {expr}: {src} devolve NULL quando o divisor é 0; {dst} para com erro no modo ANSI. NULLIF(divisor, 0) mantém o NULL."),
    "order_alias": ("fixed", "ORDER BY {expr}: {dst} does not know the alias {name} inside an expression. Its own expression was written there.",
                    "ORDER BY {expr}: {dst} não conhece o apelido {name} dentro de uma expressão. A expressão dele foi escrita no lugar."),
    "order_alias_unsure": ("warning", "ORDER BY {expr}: {name} is both an alias and a column. Inside an expression, {src} may read the alias, {dst} reads the column. Give the alias another name.",
                           "ORDER BY {expr}: {name} é apelido e também coluna. Dentro de uma expressão, {src} pode ler o apelido, {dst} lê a coluna. Dê outro nome ao apelido."),
    "round_double": ("fixed", "ROUND({expr}): {dst} only rounds to a number of decimals when the value is NUMERIC. The value was cast to DECIMAL.",
                     "ROUND({expr}): {dst} só arredonda para um número de casas quando o valor é NUMERIC. O valor ganhou CAST para DECIMAL."),
    "date_text": ("fixed", "{expr}: {dst} does not compare a date with a text. The text was cast to DATE.",
                  "{expr}: {dst} não compara data com texto. O texto ganhou CAST para DATE."),
    "date_text_unsure": ("warning", "{expr}: {dst} does not compare a date with a text. If the column is a DATE, write DATE '...' instead of '...'.",
                         "{expr}: {dst} não compara data com texto. Se a coluna for DATE, escreva DATE '...' no lugar de '...'."),
    "substr_zero": ("fixed", "{expr}: {src} reads start position 0 as 1; {dst} counts from 1 and would return one character less. Rewritten to start at 1.",
                    "{expr}: {src} lê a posição inicial 0 como 1; {dst} conta a partir de 1 e devolveria um caractere a menos. Reescrito para começar em 1."),
    "tsql_datediff_day": ("fixed", "{expr}: SQL Server counts the midnights crossed (23:59 to 00:01 is 1 day); {dst} would count elapsed time (0). Both dates are cast to DATE to keep SQL Server's count.",
                          "{expr}: o SQL Server conta as meias-noites atravessadas (23:59 até 00:01 dá 1 dia); {dst} contaria o tempo decorrido (0). As duas datas viraram DATE para manter a contagem do SQL Server."),
    "tsql_datediff": ("warning", "{expr}: SQL Server counts the {unit} boundaries crossed (31 Jan to 1 Feb is 1 month); {dst} counts whole {unit}s elapsed (0). Check the values near the edges.",
                      "{expr}: o SQL Server conta as viradas de {unit} atravessadas (31/jan até 1/fev dá 1 mês); {dst} conta {unit}s inteiros decorridos (0). Confira os valores perto das viradas."),
    "tsql_len": ("fixed", "{expr}: SQL Server's LEN ignores trailing spaces, {dst}'s LENGTH counts them. Rewritten as LENGTH(RTRIM(...)).",
                 "{expr}: o LEN do SQL Server ignora espaços no fim, o LENGTH de {dst} conta. Reescrito como LENGTH(RTRIM(...))."),
    "tsql_plus_unsure": ("warning", "{expr}: + is a sum in SQL Server when the other side is a number, and joins the two when it is text. Written as ||: put + back if the column is a number.",
                         "{expr}: no SQL Server, + é soma quando o outro lado é número e junta os dois quando é texto. Escrito como ||: volte para + se a coluna for número."),
    "tsql_convert": ("fixed", "{expr}: CONVERT style {style} written as the date pattern {pattern}.",
                     "{expr}: o estilo {style} do CONVERT virou o padrão de data {pattern}."),
    "tsql_style": ("error", "{expr}: CONVERT style {style} has no known date pattern. Write the format for {dst} by hand.",
                   "{expr}: o estilo {style} do CONVERT não tem padrão de data conhecido. Escreva o formato de {dst} à mão."),
    "tsql_date_text": ("warning", "{expr}: without a style, SQL Server writes a date as 'Dec 22 2026  1:00PM'; {dst} writes 2026-12-22 13:00:00.",
                       "{expr}: sem estilo, o SQL Server escreve a data como 'Dec 22 2026  1:00PM'; {dst} escreve 2026-12-22 13:00:00."),
    "connect_by": ("fixed", "CONNECT BY rewritten as a recursive CTE ({name}). If the data has a cycle, Oracle stops with an error and {dst} keeps going until its own limit.",
                   "CONNECT BY reescrito como CTE recursiva ({name}). Se os dados tiverem um ciclo, o Oracle para com erro e o {dst} continua até o limite dele."),
    "connect_by_order": ("warning", "Without ORDER BY, Oracle returns each parent followed by its children; a recursive CTE has no order of its own. Add an ORDER BY if the order matters.",
                         "Sem ORDER BY, o Oracle devolve cada pai seguido dos filhos; uma CTE recursiva não tem ordem própria. Acrescente ORDER BY se a ordem importar."),
    "oracle_date_minus": ("fixed", "{expr}: Oracle returns the number of days between two dates, with decimals; {dst} would return another type. Rewritten to give the same number.",
                          "{expr}: o Oracle devolve o número de dias entre duas datas, com decimais; {dst} devolveria outro tipo. Reescrito para dar o mesmo número."),
    "oracle_date_minus_unsure": ("warning", "{expr}: read as a date minus a date, which in Oracle is a number of days, and rewritten to give that number. If one side is a number, use a date minus an interval instead.",
                                 "{expr}: lido como data menos data, que no Oracle é um número de dias, e reescrito para dar esse número. Se um dos lados for número, use data menos intervalo."),
    "oracle_date_plus": ("fixed", "{expr}: date ± number moves by days in Oracle (1/24 is an hour). Rewritten as an interval, which {dst} accepts.",
                         "{expr}: data ± número anda em dias no Oracle (1/24 é uma hora). Reescrito como intervalo, que o {dst} aceita."),
    "oracle_date_math": ("error", "{expr}: date arithmetic in days has no tested conversion to {dst}. Rewrite that expression.",
                         "{expr}: conta de datas em dias não tem conversão testada para {dst}. Reescreva essa expressão."),
    "format_lost": ("error", "{expr}: the format {pattern} has no complete translation to {dst}, and the text would come out different. Rewrite that expression.",
                    "{expr}: o formato {pattern} não tem tradução completa para {dst}, e o texto sairia diferente. Reescreva essa expressão."),
    "flatten": ("warning", "FLATTEN rewritten as {name}: it needs a VARIANT column (Databricks Runtime 15.3+). For an object, pos counts the keys, while INDEX is NULL in Snowflake.",
                "FLATTEN reescrito como {name}: precisa de coluna VARIANT (Databricks Runtime 15.3+). Num objeto, pos conta as chaves, enquanto INDEX é NULL no Snowflake."),
    "regex_case": ("fixed", "{expr}: written with (?i), which ignores upper and lower case in {dst}.",
                   "{expr}: escrito com (?i), que ignora maiúsculas e minúsculas em {dst}."),
    "regex_anchor": ("fixed", "{expr}: Snowflake compares the pattern with the whole text, the other engines look for it anywhere. Rewritten to keep {src}'s result.",
                     "{expr}: o Snowflake compara o padrão com o texto inteiro, os outros motores procuram em qualquer parte. Reescrito para manter o resultado de {src}."),
    "array_contains_all": ("fixed", "{expr}: {dst} has no array containment operator. Rewritten: no element is left after removing the other array's elements.",
                           "{expr}: {dst} não tem operador de array contido em outro. Reescrito: não sobra elemento depois de tirar os do outro array."),
    "array_agg_limit": ("fixed", "{expr}: {dst} takes the order in WITHIN GROUP and has no LIMIT there. The list is cut with ARRAY_SLICE.",
                        "{expr}: {dst} recebe a ordem em WITHIN GROUP e não tem LIMIT ali. A lista é cortada com ARRAY_SLICE."),
    "array_agg_nulls": ("warning", "{expr}: {src} keeps NULLs in the list, {dst} leaves them out. Lists can come out shorter.",
                        "{expr}: {src} mantém NULL na lista, {dst} deixa de fora. As listas podem sair menores."),
    "helper_column": ("error", "SELECT * with {what}: {dst} needs a helper column for it, which would show up in the result. List the columns instead of *.",
                      "SELECT * com {what}: o {dst} precisa de uma coluna auxiliar, que apareceria no resultado. Liste as colunas em vez de *."),
    "safe_cast": ("warning", "{expr}: still returns NULL when the value does not convert. {dst}'s TRY_CAST only reads text, so the value is turned into text first; '1.5' as an integer is rounded there and NULL in {src}.",
                  "{expr}: continua devolvendo NULL quando o valor não converte. O TRY_CAST do {dst} só lê texto, então o valor vira texto antes; '1.5' como inteiro é arredondado lá e é NULL em {src}."),
    "mysql_text_number": ("fixed", "{expr}: {src} reads the text as a number, {dst} does not. The quotes were removed.",
                          "{expr}: o {src} lê o texto como número, o {dst} não. As aspas foram tiradas."),
    "now": ("warning", "NOW() written as {name}. It gives the date and time in the session's time zone; {dst} may use another one (BigQuery uses UTC).",
            "NOW() escrito como {name}. Ele dá a data e a hora no fuso da sessão; o {dst} pode usar outro (o BigQuery usa UTC)."),
    "group_by_any": ("warning", "{cols}: selected but not in GROUP BY. {src} returns the value of one row of the group; {dst} refuses it, so it became ANY_VALUE or MAX. "
                     "The result is the same when the value does not change inside the group.",
                     "{cols}: está no SELECT mas não no GROUP BY. O {src} devolve o valor de uma linha do grupo; o {dst} recusa, então virou ANY_VALUE ou MAX. "
                     "O resultado é o mesmo quando o valor não muda dentro do grupo."),
    "td_format": ("warning", "{expr}: FORMAT only changes how Teradata shows the value; here it became text with the pattern {pattern}. Remove the conversion if you need the date itself.",
                  "{expr}: FORMAT só muda como o Teradata mostra o valor; aqui virou texto com o padrão {pattern}. Tire a conversão se você precisa da data."),
    "td_sample": ("fixed", "SAMPLE applies to the whole result in Teradata and to one table in {dst}: the query was put in a subquery.",
                  "SAMPLE vale para o resultado inteiro no Teradata e para uma tabela no {dst}: a consulta foi para uma subconsulta."),
    "td_today": ("fixed", "{name} on its own is a Teradata function: written as {new}.",
                 "{name} sozinho é uma função do Teradata: escrito como {new}."),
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
    "rownum": ("error", "{expr}: ROWNUM does not exist in {dst}, and with ORDER BY Oracle numbers the rows before sorting. Rewrite it with ROW_NUMBER() OVER (...) or LIMIT.",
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
        if dialect == "tsql" and node.find(exp.TimeStrToTime):  # sqlglot adds CAST(x AS DATETIME2) around dates; the user did not
            node = node.copy().transform(lambda n: n.this if isinstance(n, exp.TimeStrToTime) else n)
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
# how many decimals AVG of a DECIMAL keeps, and a DECIMAL divided by another: engines not listed keep all of them
AVG_SCALE = {"trino": "own", "presto": "own", "athena": "own", "spark": "own + 4", "databricks": "own + 4", "hive": "own + 4", "mysql": "mysql",
             "tsql": "6", "snowflake": "12", "bigquery": "9", "redshift": "redshift"}
DIV_SCALE = {"trino": "the larger", "presto": "the larger", "athena": "the larger", "spark": "6 or more", "databricks": "6 or more", "hive": "6 or more",
             "tsql": "6 or more", "snowflake": "6", "bigquery": "9", "redshift": "redshift"}
# DATE + n adds n days there
DATE_PLUS_DAYS = {"postgres", "redshift", "oracle", "snowflake", "spark", "databricks", "hive", "duckdb", "teradata"}
SPARK_FAMILY = {"spark", "databricks", "hive"}
PRESTO_FAMILY = {"trino", "presto", "athena"}
# engines where a hierarchy can be written as WITH RECURSIVE (checked: Trino stops at 10 levels, Spark 4.0 has none)
RECURSIVE_CTE = {"postgres", "mysql", "sqlite", "duckdb", "bigquery"}
# T-SQL CONVERT styles that sqlglot has wrong
STYLES = {**sqlglot.Dialect.get_or_raise("tsql").CONVERT_FORMAT_MAPPING,
          "10": "%m-%d-%y", "11": "%y/%m/%d", "12": "%y%m%d", "13": "%d %b %Y %H:%M:%S:%f"}
# a column whose name says it is a date
DATE_NAME = re.compile(r"(^|_)(date|dt|time|timestamp|ts)(_|$)|(?<!candi)(?<!man)date$|_at$", re.I)
# days between two dates, with decimals, as Oracle's a - b
DAYS_BETWEEN = {
    "postgres": "EXTRACT(EPOCH FROM CAST(_a AS TIMESTAMP) - CAST(_b AS TIMESTAMP)) / 86400",
    "redshift": "DATEDIFF(SECOND, _b, _a) / 86400.0",
    "snowflake": "DATEDIFF(SECOND, _b, _a) / 86400.0",
    "spark": "(UNIX_TIMESTAMP(_a) - UNIX_TIMESTAMP(_b)) / 86400",
    "presto": "CAST(DATE_DIFF('SECOND', CAST(_b AS TIMESTAMP), CAST(_a AS TIMESTAMP)) AS DOUBLE) / 86400",
    "mysql": "TIMESTAMPDIFF(SECOND, _b, _a) / 86400e0",
    "duckdb": "EPOCH(CAST(_a AS TIMESTAMP) - CAST(_b AS TIMESTAMP)) / 86400",
    "bigquery": "DATETIME_DIFF(DATETIME(_a), DATETIME(_b), SECOND) / 86400",
    "tsql": "DATEDIFF_BIG(SECOND, _b, _a) / 86400.0",
    "sqlite": "JULIANDAY(_a) - JULIANDAY(_b)",
}


def _put(node, new):
    """Turn a SELECT into another one in place: the statement may hold it as its root."""
    for k in list(node.args):
        node.set(k, None)
    for k, v in new.args.items():
        node.set(k, v)


def _outside(sel, alias):
    """SELECT ... becomes SELECT ... FROM (it) AS alias, with ORDER BY, LIMIT and OFFSET on the outside. Returns the subquery."""
    inner = sel.copy()
    order, tail = inner.args.get("order"), {k: inner.args[k] for k in ("limit", "offset", "with_") if inner.args.get(k)}
    for k in ("order", *tail):
        inner.set(k, None)
    names, hidden = [p.alias_or_name.lower() for p in inner.expressions], []
    if order is not None and not any(p.is_star for p in inner.expressions):
        for i, key in enumerate(order.expressions):
            e = _selected(key.this, inner)
            same = next((n for n, p in zip(names, inner.expressions) if n and p.unalias() == e), None)
            if same is None:
                same = f"_o{i + 1}"
                hidden.append(exp.alias_(e.copy(), same))
            key.set("this", exp.column(same))
    for i, p in enumerate(inner.expressions):
        if not p.alias_or_name:
            p.replace(exp.alias_(p.copy(), f"_c{i + 1}"))
    new = exp.Select(expressions=[exp.column(p.args.get("alias") or p.this) if not p.is_star else exp.Star() for p in inner.expressions]
                     if hidden else [exp.Star()])
    inner.set("expressions", inner.expressions + hidden)
    sub = exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier(alias)))
    new.set("from_", exp.From(this=sub))
    if order is not None:
        new.set("order", order)
    for k, v in tail.items():
        new.set(k, v)
    _put(sel, new)
    return sel.args["from_"].this


def _selected(key, sel):
    """An ORDER BY key written as a position or as an alias -> the expression it stands for."""
    if isinstance(key, exp.Literal) and not key.is_string and int(key.this) <= len(sel.expressions):
        return sel.expressions[int(key.this) - 1].unalias()
    if isinstance(key, exp.Column) and not key.table:
        return next((p.this for p in sel.expressions if isinstance(p, exp.Alias) and p.alias.lower() == key.name.lower()), key)
    return key


def _hierarchy(sel, c, findings):
    """Oracle's START WITH / CONNECT BY PRIOR over one table -> a recursive CTE. Anything else stays, and check.py stops it."""
    con, frm, order = sel.args["connect"], sel.args.get("from_"), sel.args.get("order")
    t = frm.this if frm is not None else None
    if (not isinstance(t, exp.Table) or sel.args.get("joins") or t.args.get("joins") or isinstance(sel.parent, exp.SetOperation) or con.args.get("nocycle")
            or (order is not None and order.args.get("siblings")) or len(list(sel.find_all(exp.Select))) > 1
            or any(p.is_star for p in sel.expressions) or sel.find(exp.ConnectByRoot)
            or any(x.name.upper().startswith(("CONNECT_BY_", "SYS_CONNECT_BY")) or x.name.upper() in ("ROWNUM", "ROWID")
                   for x in sel.find_all(exp.Column, exp.Anonymous))):
        return
    start, rule, alias = con.args.get("start"), con.args["connect"], t.alias_or_name
    dual = t.name.lower() == "dual"

    def level(x):
        return isinstance(x, exp.Column) and not x.table and x.name.upper() == "LEVEL"
    names = {p.alias.lower() for p in sel.expressions if isinstance(p, exp.Alias)}
    cols = list({x.name.lower(): x.this for x in sel.find_all(exp.Column)
                 if not level(x) and not (not x.table and x.name.lower() in names and x.find_ancestor(exp.Order))}.values())
    priors = list(rule.find_all(exp.Prior))
    if dual != (not priors) or (dual and (cols or start is not None)) or any(not isinstance(p.this, exp.Column) or level(p.this) for p in priors) \
            or (start is not None and any(level(x) for x in start.find_all(exp.Column))):
        return
    name = "levels" if dual else re.sub(r"\W", "_", t.name) + "_tree"
    up = name if dual else "parent_row"

    def step(n):
        if isinstance(n, exp.Prior):
            return exp.column(n.this.this.copy(), table=up)
        if level(n):
            return exp.Paren(this=exp.Add(this=exp.column("level", table=up), expression=exp.Literal.number(1)))
        return exp.column(n.this.copy(), table=alias) if isinstance(n, exp.Column) else n
    rule = rule.copy().transform(step)
    first = exp.select(*[exp.column(x.copy(), table=alias) for x in cols], exp.alias_(exp.Literal.number(1), "level"))
    more = exp.select(*[exp.column(x.copy(), table=alias) for x in cols], exp.Add(this=exp.column("level", table=up), expression=exp.Literal.number(1)))
    if dual:
        more = more.from_(name).where(rule)
    else:
        first, more = first.from_(t.copy()), more.from_(t.copy()).join(exp.to_table(name).as_(up), on=rule)
        if start is not None:
            first = first.where(start.copy())
    cte = exp.CTE(this=exp.Union(this=first, expression=more, distinct=False), alias=exp.TableAlias(this=exp.to_identifier(name)))
    sel.set("with_", exp.With(expressions=[cte], recursive=True))
    sel.set("connect", None)
    tree = exp.to_table(name)
    frm.set("this", tree if dual else tree.as_(alias))
    for x in list(sel.find_all(exp.Column)):
        if level(x):
            x.this.set("this", "level")
    findings.append(c.f("connect_by", name=name))
    if order is None:
        findings.append(c.f("connect_by_order"))


def _is_date(x):
    """A value Oracle treats as a date, whatever the columns are."""
    if isinstance(x, (exp.Add, exp.Sub)):
        return isinstance(x.expression, exp.Interval)
    if isinstance(x, exp.Paren):
        return _is_date(x.this)
    if isinstance(x, exp.Coalesce):
        return any(_is_date(y) for y in [x.this, *x.expressions])
    return isinstance(x, (exp.CurrentDate, exp.CurrentTimestamp, exp.DateTrunc, exp.TimestampTrunc, exp.StrToDate, exp.StrToTime, exp.DateAdd, exp.AddMonths)) or (
        isinstance(x, exp.Cast) and x.to.is_type(*exp.DataType.TEMPORAL_TYPES))


def _date_name(x):
    """Does this read like a date column, on its own or inside MAX(), NVL() and the like?"""
    if isinstance(x, (exp.Paren, exp.Max, exp.Min, exp.Coalesce)):
        return _date_name(x.this)
    return isinstance(x, exp.Column) and bool(DATE_NAME.search(x.name))


def _number(x):
    """The value of a number, or of a sum made only of numbers such as 1/24."""
    if isinstance(x, exp.Paren):
        return _number(x.this)
    if isinstance(x, exp.Literal) and not x.is_string:
        return float(x.this)
    if isinstance(x, (exp.Div, exp.Mul)):
        a, b = _number(x.this), _number(x.expression)
        if a is not None and b:
            return a / b if isinstance(x, exp.Div) else a * b
    return None


def _oracle_dates(tree, c, findings):
    """Oracle: date - date is a number of days, date - 7 is a week before. Deepest first, so a - 7 - b works."""
    for op in reversed(list(tree.find_all(exp.Add, exp.Sub))):
        a, b = op.this, op.expression
        known, other = _is_date(a) or _date_name(a), _is_date(b) or _date_name(b)
        n = _number(b)
        if known and n is not None:
            days, unit = (n, "DAY") if n == int(n) else (round(n * 86400), "SECOND")
            if unit == "SECOND" and not isinstance(a, exp.CurrentTimestamp):
                a = exp.Cast(this=a.copy(), to=exp.DataType.build("TIMESTAMP"))
            shift = exp.Interval(this=exp.Literal.string(str(int(days))), unit=exp.Var(this=unit))
            if c.dst in ("tsql", "sqlite", "clickhouse", "teradata"):
                if c.dst != "tsql":
                    findings.append(c.f("oracle_date_math", expr=_short(op, c.src)))
                    continue
                sign = 1 if isinstance(op, exp.Add) else -1
                new = exp.DateAdd(this=a.copy(), expression=exp.Literal.number(sign * int(days)), unit=exp.Var(this=unit))
            else:
                new = type(op)(this=a.copy(), expression=shift)
            findings.append(c.f("oracle_date_plus", expr=_short(op, c.src)))
            op.replace(new)
        elif isinstance(op, exp.Sub) and (known or other) and not isinstance(b, exp.Interval):
            text = DAYS_BETWEEN.get(c.dst) or DAYS_BETWEEN.get(fam(c.dst))
            if text is None:
                findings.append(c.f("oracle_date_math", expr=_short(op, c.src)))
                continue
            sure = known and other and (_is_date(a) or _is_date(b))
            findings.append(c.f("oracle_date_minus" if sure else "oracle_date_minus_unsure", expr=_short(op, c.src)))
            new = sqlglot.parse_one(text, read=c.dst)
            for col in list(new.find_all(exp.Column)):
                col.replace((a if col.name == "_a" else b).copy())
            op.replace(exp.Paren(this=new) if isinstance(op.parent, (exp.Binary, exp.Unary)) and not isinstance(op.parent, exp.Paren) else new)


def _text(x):
    """Is this text for sure?"""
    if isinstance(x, exp.Paren):
        return _text(x.this)
    if isinstance(x, exp.Add):
        return _text(x.this) or _text(x.expression)
    return (isinstance(x, exp.Literal) and x.is_string) or (isinstance(x, exp.Cast) and x.to.is_type(*exp.DataType.TEXT_TYPES)) or isinstance(
        x, (exp.DPipe, exp.Concat, exp.ConcatWs, exp.Upper, exp.Lower, exp.Trim, exp.Substring, exp.Left, exp.Right, exp.Replace, exp.TimeToStr, exp.ToChar)) or (
        isinstance(x, exp.Coalesce) and any(_text(y) for y in [x.this, *x.expressions]))


def _date_format(node, value, pattern, c, findings):
    """A date-to-text call with the source's own pattern -> one sqlglot can translate, or an error when part of it would be lost."""
    py = c.S.format_time(exp.Literal.string(pattern))
    py = py.this if isinstance(py, exp.Expression) else str(py).strip("'")
    if re.search(r"[A-Za-z]", re.sub(r"%-?[A-Za-z](?!_)", "", py)):
        findings.append(c.f("format_lost", expr=_short(node, c.src), pattern=pattern))
        return None
    new = exp.TimeToStr(this=value.copy(), format=exp.Literal.string(py))
    new.meta["pattern"] = pattern  # as the user wrote it, for the message
    return new


ORDER_ALIAS_ALONE = {"postgres", "redshift", "tsql"}  # ORDER BY alias works there, ORDER BY alias + 1 does not


def _order_alias(sel, c, findings):
    order = sel.args.get("order")
    made = {e.alias.lower(): e.this for e in sel.expressions if isinstance(e, exp.Alias)}
    if not order or not made:
        return
    inside = {id(x) for x in order.find_all(exp.Column)}
    columns = {x.name.lower() for x in sel.find_all(exp.Column) if id(x) not in inside}
    for o in order.expressions:
        key = o.this if isinstance(o, exp.Ordered) else o
        if isinstance(key, exp.Column):
            continue
        for col in list(key.find_all(exp.Column)):
            name = col.name.lower()
            if col.table or name not in made or (isinstance(made[name], exp.Column) and made[name].name.lower() == name):
                continue
            if name in columns:
                findings.append(c.f("order_alias_unsure", expr=_short(key, c.src), name=col.name))
            else:
                findings.append(c.f("order_alias", expr=_short(key, c.src), name=col.name))
                col.replace(exp.paren(made[name].copy()) if isinstance(made[name], exp.Binary) else made[name].copy())


def _to_mysql(sel, c, findings):
    """FULL JOIN, which MySQL does not have, and the NULLS order of a grouped expression."""
    full = [j for j in sel.args.get("joins") or [] if j.side == "FULL"]
    counts = any(x.find_ancestor(exp.Select) is sel for e in sel.expressions for x in e.find_all(exp.AggFunc, exp.Window))
    if full and (len(full) > 1 or counts or any(sel.args.get(k) for k in ("group", "distinct", "having", "order", "limit"))):
        findings.append(c.f("full_join"))
    group, order = sel.args.get("group"), sel.args.get("order")
    if not group or not order:
        return
    out = []
    for o in order.expressions:
        first, natural = bool(o.args.get("nulls_first")), not o.args.get("desc")
        if not isinstance(o.this, exp.Column) and o.this in group.expressions and first != natural:
            # sqlglot would write the expression again in a CASE, and MySQL only takes a grouped expression as it is
            null = exp.Is(this=exp.AnyValue(this=o.this.copy()), expression=exp.null())
            out.append(exp.Ordered(this=exp.Case(ifs=[exp.If(this=null, true=exp.Literal.number(int(not first)))], default=exp.Literal.number(int(first))), nulls_first=True))
            o.set("nulls_first", natural)
        out.append(o)
    order.set("expressions", out)


_DAY_TEXT = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")


def _a_date(n):
    n = n.unnest()
    if isinstance(n, (exp.Add, exp.Sub)):
        return _a_date(n.this)
    return isinstance(n, (exp.CurrentDate, exp.DateAdd, exp.DateSub, exp.TsOrDsToDate)) or (isinstance(n, exp.Cast) and n.to.is_type(exp.DataType.Type.DATE))


def _date_text(tree, c, findings):
    """A text that looks like a day, compared with a date (cast) or with a column of unknown type (a warning)."""
    for n in list(tree.find_all(exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between, exp.In)):
        sides = [n.this, n.args.get("low"), n.args.get("high")] if isinstance(n, exp.Between) else [n.this, *n.expressions] if isinstance(n, exp.In) else [n.this, n.expression]
        texts = [(x, _DAY_TEXT.fullmatch(x.this)) for x in sides if isinstance(x, exp.Literal) and x.is_string]
        texts = [(x, m) for x, m in texts if m]
        if not texts:
            continue
        if any(x is not None and _a_date(x) for x in sides):
            findings.append(c.f("date_text", expr=_short(n, c.src)))
            for x, m in texts:
                x.replace(exp.cast(exp.Literal.string(f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}"), "DATE"))
        elif any(isinstance(x, exp.Column) for x in sides):
            findings.append(c.f("date_text_unsure", expr=_short(n, c.src)))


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

    avgs = [a for a in tree.find_all(exp.Avg) if not any(x.to.is_type(exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT) for x in a.find_all(exp.Cast))]
    if avgs and AVG_SCALE.get(c.src) != AVG_SCALE.get(c.dst):
        findings.append(c.f("avg_scale", expr=_short(avgs[0], c.src)))
    if divs and "mysql" not in (c.src, c.dst) and DIV_SCALE.get(c.src) != DIV_SCALE.get(c.dst) and not any(f["code"] == "int_div" for f in findings):
        findings.append(c.f("div_scale", expr=_short(divs[0], c.src)))
    for d in list(tree.find_all(exp.Div)):  # x / 0
        by = d.expression.unnest()
        if isinstance(by, exp.Nullif) or (isinstance(by, exp.Literal) and not by.is_string and float(by.this) != 0):
            continue
        if c.src == "duckdb" and c.dst not in ("duckdb", "clickhouse"):
            findings.append(c.f("div_zero", expr=_short(d, c.src)))
        elif c.src in ("mysql", "sqlite") and c.dst in SPARK_FAMILY:
            findings.append(c.f("div_null", expr=_short(d, c.src)))
            d.set("expression", exp.Nullif(this=d.expression.copy(), expression=exp.Literal.number(0)))
    if c.dst == "postgres" and c.src != "postgres":
        for r in tree.find_all(exp.Round):
            if r.args.get("decimals") is not None and (any(x.to.is_type(exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT) for x in r.this.find_all(exp.Cast))
                                                       or (r.this.find(exp.Div) and not S.TYPED_DIVISION)):
                if not (isinstance(r.this, exp.Cast) and r.this.to.is_type(exp.DataType.Type.DECIMAL)):
                    findings.append(c.f("round_double", expr=_short(r.this, c.src)))
                    r.set("this", exp.Cast(this=r.this.copy(), to=exp.DataType.build("DECIMAL")))

    # 2e'. an alias of the SELECT inside an ORDER BY expression
    if c.dst in ORDER_ALIAS_ALONE and c.src not in ORDER_ALIAS_ALONE:
        for sel in tree.find_all(exp.Select):
            _order_alias(sel, c, findings)

    # 2e''. a date next to a text
    if c.dst in PRESTO_FAMILY and c.src not in PRESTO_FAMILY:
        _date_text(tree, c, findings)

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
        for n in list(tree.find_all(exp.National)):
            n.replace(exp.Literal.string(n.name))
        for cv in list(tree.find_all(exp.Convert)):
            to, value, style = cv.this, cv.expression, cv.args.get("style")
            text = to.is_type(*exp.DataType.TEXT_TYPES)
            if text and not to.expressions and to.this != exp.DataType.Type.TEXT:
                to = exp.DataType.build(to.this, expressions=[exp.DataTypeParam(this=exp.Literal.number(30))])
            value, date = value.copy(), to.is_type(*exp.DataType.TEMPORAL_TYPES)
            if style is not None and (text or date):
                fmt = STYLES.get(style.name)
                if fmt is None:
                    findings.append(c.f("tsql_style", expr=_short(cv, c.src), style=style.name))
                else:
                    lit = exp.Literal.string(fmt)
                    value = exp.TimeToStr(this=value, format=lit) if text else (
                        exp.StrToDate if to.is_type(exp.DataType.Type.DATE) else exp.StrToTime)(this=value, format=lit)
                    pattern = (re.findall(r"'([^']*)'", value.sql(c.dst)) or ["?"])[-1]
                    findings.append(c.f("tsql_convert", expr=_short(cv, c.src), style=style.name, pattern=pattern))
            elif text and (_is_date(value) or _date_name(value)):
                findings.append(c.f("tsql_date_text", expr=_short(cv, c.src)))
            cv.replace(value if date and value is not cv.expression and isinstance(value, (exp.StrToDate, exp.StrToTime)) else
                       (exp.TryCast if cv.args.get("safe") else exp.Cast)(this=value, to=to.copy()))
        for dd in list(tree.find_all(exp.DateDiff)):
            unit = (dd.args.get("unit").name if dd.args.get("unit") is not None else "DAY").upper()
            if unit in ("DAY", "DAYS", "DD", "D", "DAYOFYEAR", "DY", "Y"):
                findings.append(c.f("tsql_datediff_day", expr=_short(dd, c.src)))
                for k in ("this", "expression"):
                    side = dd.args[k].this if isinstance(dd.args[k], exp.TimeStrToTime) else dd.args[k]
                    dd.set(k, exp.Cast(this=side.copy(), to=exp.DataType.build("DATE")))
                if c.dst in ("postgres", "oracle"):  # date - date is already a number of days there (Oracle's DATE keeps the time)
                    a, b = dd.this.copy(), dd.expression.copy()
                    if c.dst == "oracle":
                        a, b = exp.Anonymous(this="TRUNC", expressions=[a]), exp.Anonymous(this="TRUNC", expressions=[b])
                    days = exp.Sub(this=a, expression=b)
                    dd.replace(exp.Paren(this=days) if isinstance(dd.parent, (exp.Binary, exp.Unary)) else days)
            elif c.dst not in ("snowflake", "redshift"):
                findings.append(c.f("tsql_datediff", expr=_short(dd, c.src), unit=unit.lower()))
        for ln in list(tree.find_all(exp.Length)):
            if isinstance(ln.parent, exp.Length) or ln.find_ancestor(exp.Trim):
                continue
            findings.append(c.f("tsql_len", expr=_short(ln, c.src)))
            inner = ln.this.this if isinstance(ln.this, exp.Cast) else ln.this
            ln.set("this", exp.Trim(this=inner.copy(), position="TRAILING"))
        for add in list(tree.find_all(exp.Add)):  # a + ' ' + b is one chain: when a part is text, all of it is
            parts, n = [], add
            while isinstance(n, exp.Add):
                parts.insert(0, n.expression)
                n = n.this
            parts.insert(0, n)
            if isinstance(add.parent, exp.Add) and add.parent.this is add or not any(_text(x) for x in parts) or any(_number(x) is not None for x in parts):
                continue
            sure = any(_text(x) and not (isinstance(x, exp.Literal) and re.fullmatch(r"\s*[-+]?[\d.]+\s*", x.this)) for x in parts)
            findings.append(c.f("tsql_plus_concat" if sure else "tsql_plus_unsure", expr=_short(add, c.src)))
            if c.dst == "mysql":
                new = exp.Concat(expressions=[x.copy() for x in parts], safe=False, coalesce=False)
            else:
                new = parts[0].copy()
                for x in parts[1:]:
                    new = exp.DPipe(this=new, expression=x.copy())
            add.replace(new)
    if c.src == "oracle" and c.dst != "oracle":
        if c.dst in RECURSIVE_CTE:
            for sel in list(tree.find_all(exp.Select)):
                if sel.args.get("connect"):
                    before = sel.args.get("with_")
                    sel.set("with_", None)
                    _hierarchy(sel, c, findings)
                    if before is not None:
                        after = sel.args.get("with_")
                        sel.set("with_", exp.With(expressions=before.expressions + (after.expressions if after else []), recursive=bool(after) or before.recursive))
        for d in list(tree.find_all(exp.StrToDate)):  # an Oracle DATE has a time of day, the others' DATE does not
            if re.search(r"%-?[HIMS]", d.text("format")):
                d.replace(exp.StrToTime(this=d.this.copy(), format=d.args["format"].copy()))
        _oracle_dates(tree, c, findings)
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
            rest = [x for x in where.this.flatten() if x is not cmp] if where is not None and isinstance(where.this, exp.And) else []
            # ROWNUM counts rows before grouping, windows and ORDER BY: only then is it a LIMIT
            simple = (isinstance(cmp, (exp.LTE, exp.LT, exp.EQ)) and cmp.this is col and isinstance(cmp.expression, exp.Literal)
                      and where is not None and (where.this is cmp or cmp.parent is where.this and isinstance(where.this, exp.And) or any(cmp is x for x in where.this.flatten()) and rest)
                      and not (isinstance(cmp, exp.EQ) and cmp.expression.this != "1")
                      and not any(sel.args.get(k) for k in ("order", "limit", "group", "distinct", "having", "joins", "connect"))
                      and not any(p.find(exp.AggFunc, exp.Window) for p in sel.expressions))
            frm = sel.args.get("from_")
            sub = frm.this.this if frm is not None and isinstance(frm.this, exp.Subquery) else None
            if simple and isinstance(sub, exp.Select) and sub.args.get("order") and (rest or sub.args.get("limit")):
                simple = False  # the filter runs on the sorted rows: the order would not reach the LIMIT
            if simple:
                n = int(cmp.expression.this) - (1 if isinstance(cmp, exp.LT) else 0)
                findings.append(c.f("rownum_limit"))
                sel.set("where", exp.Where(this=exp.and_(*[x.copy() for x in rest])) if rest else None)
                # next to its ORDER BY: some engines (Trino) ignore the order of a subquery without a LIMIT
                (sub if isinstance(sub, exp.Select) and sub.args.get("order") else sel).set("limit", exp.Limit(expression=exp.Literal.number(n)))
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
        def plain_date(x):
            return isinstance(x, exp.CurrentDate) or (isinstance(x, exp.Cast) and x.to.is_type(exp.DataType.Type.DATE))
        for op in list(tree.find_all(exp.Add, exp.Sub)):
            a, b = op.this, op.expression
            if plain_date(a) and isinstance(b, exp.Literal) and not b.is_string:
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

    # 2i. third review (Dec 2026, external, output run on PostgreSQL 16 and Spark 4.0.1): invalid or different SQL that
    # left as clean. tests/test_review_defects.py has one test per defect.
    if c.src == "teradata" and c.dst != "teradata":
        for col in list(tree.find_all(exp.Column)):
            now = {"DATE": exp.CurrentDate, "TIME": exp.CurrentTime, "USER": exp.CurrentUser}.get(col.name.upper())
            if now and not col.table and not col.this.args.get("quoted"):
                findings.append(c.f("td_today", name=col.name.upper(), new=now().sql(c.dst)))
                col.replace(now())
        for ph in list(tree.find_all(exp.FormatPhrase, exp.Cast)):
            fmt = ph.args.get("format")
            if fmt is None or isinstance(ph, exp.Cast) and not ph.to.is_type(exp.DataType.Type.UNKNOWN):
                continue
            new = None
            if re.fullmatch(r"([YMDHS]|MI|[-/.: ])+", fmt.this, re.I):
                new = _date_format(ph, ph.this, re.sub(r"HH(?!24)", "HH24", fmt.this.upper()), c, findings)
            else:
                findings.append(c.f("format_lost", expr=_short(ph, c.src), pattern=fmt.this))
            if new is None:
                continue
            # CAST(CAST(d AS FORMAT ...) AS CHAR(n)) and d (FORMAT ...) (CHAR(n)) are how Teradata makes text on purpose
            if not isinstance(ph.parent, (exp.Cast, exp.TeradataConversion)):
                findings.append(c.f("td_format", expr=_short(ph, c.src), pattern=fmt.this))
            ph.replace(new)
        for tc in list(tree.find_all(exp.TeradataConversion)):
            if isinstance(tc.this, exp.TimeToStr) and tc.args.get("to") is not None:
                tc.replace(exp.Cast(this=tc.this.copy(), to=tc.args["to"].copy()))
        for sel in list(tree.find_all(exp.Select)):
            tables = [sel.args["from_"].this] + [j.this for j in sel.args.get("joins") or []] if sel.args.get("from_") else []
            smp = sel.args.get("sample") or next((t.args["sample"] for t in tables if isinstance(t, exp.Table) and t.args.get("sample")), None)
            plain = len(tables) == 1 and not sel.args.get("sample") and not sel.args.get("distinct") and not any(p.find(exp.AggFunc, exp.Window) for p in sel.expressions)
            if smp is None or plain or c.dst != "snowflake":
                continue
            for holder in [sel, *tables]:
                holder.set("sample", None)
            findings.append(c.f("td_sample"))
            _outside(sel, "_s").set("sample", smp.copy())

    # text made from a date or a number with the source's pattern: sqlglot keeps it as it was, or drops it
    if c.cross and c.src in ("snowflake", "oracle", "redshift", "teradata") and c.dst not in ("postgres", "redshift", "snowflake", "oracle", "teradata"):
        for ch in list(tree.find_all(exp.ToChar)):
            fmt = ch.args.get("format")
            if fmt is None:
                continue
            if not isinstance(fmt, exp.Literal) or re.search(r"[09X]|^TM|^RN", re.sub(r"HH(24|12)|FF\d", "", fmt.this.upper())):
                if not (c.dst == "databricks" and isinstance(fmt, exp.Literal)):
                    findings.append(c.f("format_lost", expr=_short(ch, c.src), pattern=_short(fmt, c.src)))
                continue
            new = _date_format(ch, ch.this, fmt.this, c, findings)
            if new is not None:
                ch.replace(new)

    if c.src == "snowflake" and c.dst == "databricks":
        for fl in list(tree.find_all(exp.Lateral, exp.TableFromRows)):
            ex, al = fl.this, fl.args.get("alias")
            if not isinstance(ex, exp.Explode) or al is None or not al.name:
                continue
            args = {(x.name if isinstance(x, exp.Kwarg) else "input").lower(): (x.expression if isinstance(x, exp.Kwarg) else x) for x in [ex.this, *ex.expressions]}
            sel, names = fl.find_ancestor(exp.Select), {"index": "pos", "key": "key", "value": "value"}
            mine = [x for x in sel.find_all(exp.Column) if x.table.lower() == al.name.lower() or (not x.table and x.name.lower() in ("index", "seq", "path", "this"))]
            if set(args) - {"input", "outer"} or any(x.name.lower() not in names or isinstance(x.this, exp.Star) for x in mine):
                continue  # RECURSIVE, PATH, SEQ and THIS have no equivalent: check.py stops it
            for x in mine:
                x.set("this", exp.to_identifier(names[x.name.lower()]))
            fn = "VARIANT_EXPLODE_OUTER" if isinstance(args.get("outer"), exp.Boolean) and args["outer"].this else "VARIANT_EXPLODE"
            findings.append(c.f("flatten", name=fn))
            fl.replace(exp.Lateral(this=exp.Anonymous(this=fn, expressions=[args["input"].copy()]), alias=exp.TableAlias(this=al.this.copy())))

    if c.cross:
        # ~* and the like. Snowflake compares the whole text, the others search inside it
        for rx in list(tree.find_all(exp.RegexpILike, exp.RegexpLike)):
            ci, pat, new = isinstance(rx, exp.RegexpILike), rx.expression, None

            def around(before, after=""):
                if isinstance(pat, exp.Literal):
                    return exp.Literal.string(before + pat.this + after)
                return exp.Concat(expressions=[exp.Literal.string(before), pat.copy()] + ([exp.Literal.string(after)] if after else []), safe=False, coalesce=False)
            if rx.args.get("full_match"):
                new = exp.RegexpLike(this=rx.this.copy(), expression=around("^(?:", ")$"), flag=rx.args.get("flag"))
                findings.append(c.f("regex_anchor", expr=_short(rx, c.src)))
            elif c.dst == "snowflake":
                flags_ = [exp.Literal.number(1), exp.Literal.number(1), exp.Literal.number(0), exp.Literal.string("i")] if ci else []
                new = exp.GT(this=exp.Anonymous(this="REGEXP_INSTR", expressions=[rx.this.copy(), pat.copy(), *flags_]), expression=exp.Literal.number(0))
                findings.append(c.f("regex_anchor", expr=_short(rx, c.src)))
            elif ci and c.dst in SPARK_FAMILY | PRESTO_FAMILY | {"bigquery", "mysql"}:
                new = exp.RegexpLike(this=rx.this.copy(), expression=around("(?i)"))
                findings.append(c.f("regex_case", expr=_short(rx, c.src)))
            if new is not None:
                rx.replace(new)

    if c.src in ("postgres", "duckdb") and c.dst in {"spark", "databricks"} | PRESTO_FAMILY:
        size = "ARRAY_SIZE" if fam(c.dst) == "spark" else "CARDINALITY"
        for op in list(tree.find_all(exp.ArrayContainsAll, exp.ArrayContainedBy)):
            whole, part = (op.this, op.expression) if isinstance(op, exp.ArrayContainsAll) else (op.expression, op.this)
            if isinstance(whole, exp.Array) or isinstance(part, exp.Array):  # otherwise it may be JSON
                findings.append(c.f("array_contains_all", expr=_short(op, c.src)))
                left = exp.Anonymous(this="ARRAY_EXCEPT", expressions=[part.copy(), whole.copy()])
                op.replace(exp.EQ(this=exp.Anonymous(this=size, expressions=[left]), expression=exp.Literal.number(0)))
        for op in list(tree.find_all(exp.ArrayOverlaps)):
            op.replace(exp.Anonymous(this="ARRAYS_OVERLAP", expressions=[op.this.copy(), op.expression.copy()]))

    # DISTINCT ON and QUALIFY: sqlglot drops the final ORDER BY or leaves it, with the LIMIT, before the filter
    for sel in list(tree.find_all(exp.Select)):
        distinct, qualify = sel.args.get("distinct"), sel.args.get("qualify")
        on = distinct.args.get("on") if distinct is not None and c.dst not in check.DISTINCT_ON else None
        if on is None and (qualify is None or c.dst in check.QUALIFY):
            continue
        if any(p.is_star for p in sel.expressions) and c.dst not in check.QUALIFY:
            findings.append(c.f("helper_column", what="QUALIFY" if qualify else "DISTINCT ON"))
            continue
        order = sel.args.get("order")
        if on is not None:
            by = [_selected(x, sel).copy() for x in (on.expressions if isinstance(on, exp.Tuple) else [on])]
            keys = [exp.Ordered(**{**{k: v for k, v in o.args.items()}, "this": _selected(o.this, sel).copy()}) for o in order.expressions] if order is not None else [x.copy() for x in by]
            first = exp.Window(this=exp.RowNumber(), partition_by=by, order=exp.Order(expressions=keys), over="OVER")
            sel.set("distinct", None)
            sel.set("qualify", exp.Qualify(this=exp.EQ(this=first, expression=exp.Literal.number(1))))
        if c.dst not in check.QUALIFY and any(sel.args.get(k) for k in ("order", "limit", "offset")):
            _outside(sel, "_q")

    if c.dst == "snowflake" and c.cross:
        for tc in list(tree.find_all(exp.TryCast)):
            if tc.args.get("safe") and not tc.to.is_type(*exp.DataType.TEXT_TYPES) and not tc.args.get("requires_string"):
                if tc.to.is_type(*exp.DataType.NUMERIC_TYPES, *exp.DataType.TEMPORAL_TYPES, exp.DataType.Type.BOOLEAN):
                    findings.append(c.f("safe_cast", expr=_short(tc, c.src)))
                    if not _text(tc.this):
                        tc.set("this", exp.Cast(this=tc.this.copy(), to=exp.DataType.build("VARCHAR")))
                    tc.set("requires_string", True)
        for ag in list(tree.find_all(exp.ArrayAgg)):
            top, value, cut, order = ag.parent if isinstance(ag.parent, exp.IgnoreNulls) else ag, ag.this, None, None
            if isinstance(value, exp.Limit):
                cut, value = value.expression, value.this
            if isinstance(value, exp.Order):
                order, value = value, value.this
            if order is None and cut is None or isinstance(ag.parent, exp.WithinGroup):
                continue
            expr = _short(top, c.src)
            new = exp.ArrayAgg(this=value.copy())
            if order is not None:
                new = exp.WithinGroup(this=new, expression=exp.Order(expressions=[o.copy() for o in order.expressions]))
            if cut is not None:
                new = exp.Anonymous(this="ARRAY_SLICE", expressions=[new, exp.Literal.number(0), cut.copy()])
                findings.append(c.f("array_agg_limit", expr=expr))
            top.replace(new)
    if c.src in {"postgres", "duckdb"} | PRESTO_FAMILY and c.dst in SPARK_FAMILY | {"snowflake"}:
        ag = next((x for x in tree.find_all(exp.ArrayAgg) if not isinstance(x.parent, exp.IgnoreNulls) and not x.find_ancestor(exp.Filter)
                   and not (c.dst in SPARK_FAMILY and x.find(exp.Order))), None)  # with an order it becomes a list of structs, which keeps NULLs
        if ag is not None:
            findings.append(c.f("array_agg_nulls", expr=_short(ag, c.src)))

    if c.src in ("mysql", "sqlite") and c.dst not in ("mysql", "sqlite"):
        for op in list(tree.find_all(exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)):
            texts = [x for x in (op.this, op.expression) if isinstance(x, exp.Literal) and x.is_string and re.fullmatch(r"\s*\d+(\.\d+)?\s*", x.this)]
            if texts:
                findings.append(c.f("mysql_text_number", expr=_short(op, c.src)))
            for x in texts:
                x.replace(exp.Literal.number(x.this.strip()))
    if c.src == "mysql" and c.dst != "mysql":
        for dd in list(tree.find_all(exp.DateDiff)):  # MySQL counts from date to date, whatever the time of day
            for k in ("this", "expression"):
                dd.set(k, exp.Cast(this=dd.args[k].unnest().copy(), to=exp.DataType.build("DATE")))
        for fn in list(tree.find_all(exp.Anonymous)):
            if fn.name.lower() == "now" and "now" not in (check.functions(c.dst) or ()):
                new = exp.CurrentDatetime() if c.dst == "bigquery" else exp.CurrentTimestamp()
                findings.append(c.f("now", name=new.sql(c.dst)))
                fn.replace(new)
        loose = check.ungrouped(tree) if c.dst not in check.LOOSE_GROUP_BY else []
        for col in loose:
            anyv = (exp.Max if c.dst == "postgres" else exp.AnyValue)(this=col.copy())  # PostgreSQL has ANY_VALUE only from 16 on
            col.replace(exp.alias_(anyv, col.this.copy()) if isinstance(col.parent, exp.Select) else anyv)
        if loose:
            findings.append(c.f("group_by_any", cols=", ".join(dict.fromkeys(x.sql(c.src) for x in loose))))
    if c.dst == "mysql" and c.src != "mysql":
        for sel in tree.find_all(exp.Select):
            _to_mysql(sel, c, findings)
    if c.dst == "mysql" and c.src != "mysql":  # sqlglot writes DATEDIFF(a, b), which is days, for every unit
        for dd in list(tree.find_all(exp.DateDiff)):
            unit = dd.args["unit"].name.upper() if dd.args.get("unit") is not None else "DAY"
            if unit in ("SECOND", "MINUTE", "HOUR", "WEEK", "MONTH", "QUARTER", "YEAR"):
                dd.replace(exp.Anonymous(this="TIMESTAMPDIFF", expressions=[exp.Var(this=unit), dd.expression.copy(), dd.this.copy()]))
    if c.dst == "postgres" and c.src not in ("postgres", "redshift"):  # the other engines read JSON from plain text
        for js in list(tree.find_all(exp.JSONExtract, exp.JSONExtractScalar)):
            if not (isinstance(js.this, (exp.JSONExtract, exp.ParseJSON)) or isinstance(js.this, exp.Cast) and js.this.to.is_type(exp.DataType.Type.JSON)):
                js.set("this", exp.Cast(this=js.this.copy(), to=exp.DataType.build("JSON")))

    if c.dst in ("mysql", "postgres", "redshift", "tsql") and c.cross:  # they ask for a name on every subquery in FROM (PostgreSQL up to 15)
        for i, sub in enumerate(x for x in tree.find_all(exp.Subquery) if isinstance(x.parent, (exp.From, exp.Join)) and not x.alias):
            sub.set("alias", exp.TableAlias(this=exp.to_identifier(f"_t{i + 1}")))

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
                before = st.meta.get("pattern", before)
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
    if any(f["code"] == "rownum" for f in findings):  # already said, with what to do about it
        bad = [b for b in bad if "ROWNUM" not in b[1].get("what", "")]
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
# no two teams work at the same pace: every total is shown as a range, from half to double the rates
EFFORT_LOW, EFFORT_HIGH = 0.5, 2


def _hours(it):
    loc = it.get("loc") or (it["source"].count("\n") + 1)
    return EFFORT[_status(it)] + (0.5 * (loc // 20) if it["kind"] == "procedure" else 0)


def _hours_range(h, digits=1):
    return {"hours": round(h, digits), "hours_low": round(h * EFFORT_LOW, digits), "hours_high": round(h * EFFORT_HIGH, digits)}


def _span(low, high, lang):
    """"3 to 12", or "3 a 12"."""
    a, b = f"{low:g}", f"{high:g}"
    return f"{a} a {b}".replace(".", ",") if lang == "pt" else f"{a} to {b}"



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
        hours = _hours_range(_hours(it), 2)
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
                     " ".join(dict.fromkeys(f["code"] for f in it["findings"])), "yes" if st in ("clean", "fixed") else "no",
                     hours["hours_low"], hours["hours_high"]))
    n = len(items) or 1
    nums = _numbers(items)
    auto, review, manual, unverified = (nums[k] for k in ("auto", "review", "manual", "unverified"))
    src = LEGACY.get(r["source"]) or DIALECTS.get(r["source"], r["source"])
    if r["source"] == PYSPARK:
        src = "PySpark"
    dst = _name(r["target"])
    W = (lambda en, ptx: ptx if pt else en)
    L = [f"# {W('Migration assessment', 'Avaliação de migração')}: {src} → {dst}", "",
         W(f"Generated by Shiftproof {ENGINE_VERSION}. Each converted statement was read back with {dst}'s rules; what did not pass is marked below. The results were not compared. Nothing left this machine.",
           f"Gerado pelo Shiftproof {ENGINE_VERSION}. Cada comando convertido foi relido com as regras de {dst}; o que não passou está marcado abaixo. Os resultados não foram comparados. Nada saiu desta máquina."), "",
         *_executive_md(executive(items, nums, src=src, dst=dst, lang=lang), lang),
         f"## {W('Summary', 'Resumo')}", "",
         f"| | |", "|---|---|",
         f"| {W('Statements', 'Comandos')} | {len(items)} |",
         f"| {W('Lines of SQL', 'Linhas de SQL')} | {sum(x[3] for x in rows)} |",
         f"| {W('Converted and passed the check', 'Convertidos e aprovados na verificação')} | {auto} ({round(100 * auto / n)}%) |",
         f"| {W('Converted, need a check', 'Convertidos, precisam de conferência')} | {review} ({round(100 * review / n)}%) |",
         f"| {W('Not verified (route without end-to-end tests)', 'Não verificados (rota sem testes de ponta a ponta)')} | {unverified} ({round(100 * unverified / n)}%) |",
         f"| {W('Need manual work (errors, procedures)', 'Precisam de trabalho manual (erros, procedures)')} | {manual} ({round(100 * manual / n)}%) |",
         f"| {W('Readiness score', 'Prontidão')} | **{'-' if nums['readiness'] is None else str(nums['readiness']) + '%'}** |",
         f"| {W('Effort (estimate)', 'Esforço (estimativa)')} | **{_span(nums['hours_low'], nums['hours_high'], lang)} h** |", "",
         W("Readiness counts only the statements that passed the check with nothing to review. The effort is an estimate, not a measurement: fixed rates per statement "
           "(clean 0.1 h, fixed 0.25 h, not verified 0.5 h, to check 1 h, error 3 h, procedure 4 h + 0.5 h per 20 lines), shown from half to double. Replace them with your team's numbers.",
           "A prontidão conta só os comandos que passaram na verificação sem nada a conferir. O esforço é uma estimativa, não uma medição: valores fixos por comando "
           "(limpo 0,1 h, corrigido 0,25 h, não verificado 0,5 h, conferir 1 h, erro 3 h, procedure 4 h + 0,5 h a cada 20 linhas), mostrados da metade ao dobro. Troque pelos números da sua equipe."), ""]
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
    L += [f"| `{x[0]}` | {x[1]} | {x[2]} | {x[3]} | {x[4]} | {_span(x[9], x[10], lang)} |" for x in sorted(rows, key=lambda x: (order[x[4]], -x[3]))] + [""]
    head = "name,kind,line,lines,status,errors,warnings,findings,passed_check,est_hours_low,est_hours_high"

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


MAX_COLS = 20  # a fingerprint with more would be slow on wide tables; what is left out is named in the checks and in verify


def fingerprint(name, select_sql, kind, dialect, out_dialect, max_cols=MAX_COLS):
    """A query that sums up a result set: row count, then non-NULL and distinct counts per column.
    The same fingerprint run on two engines must give the same numbers. Returns the query and every output column."""
    every = _output_columns(select_sql, dialect)
    cols = every[:max_cols]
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
    return exp.select(*proj).from_(src).sql(out_dialect, pretty=True), every


def parity_checks(items, order, c, head):
    by = {it["name"]: it for it in items}
    L = [f"-- Parity checks {head}.",
         f"-- Run each pair after the objects exist on both engines. Every number must match:",
         f"-- the row count, and the non-NULL and distinct counts of each column.",
         f"-- This is a fingerprint, not every row: cli.py verify adds sums, first and last values and a sample of rows.",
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
        cut = cols[MAX_COLS:]
        if cut:
            note = f"  (WARNING: only the first {MAX_COLS} of {len(cols)} columns)"
        L += [f"-- ==== {n}{note}"] + ([f"-- not compared: {', '.join(cut)}"] if cut else []) + [f"-- on {c.sname}:", src_q + ";", "", f"-- on {c.dname}:", dst_q + ";", ""]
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
        "source": src, "target": dst, "level": level(src, dst), "output": fmt, "outputs": allowed,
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
    """Readiness and effort for a list of items, the same rules as the assessment. Ready = passed the check, nothing to review."""
    st = [_status(it) for it in items]
    auto = sum(1 for x in st if x in ("clean", "fixed"))
    return {"statements": len(items), "auto": auto, "review": sum(1 for x in st if x in ("warning", "command")),
            "unverified": st.count("unverified"), "manual": sum(1 for x in st if x in ("error", "procedure")),
            "readiness": 100 * auto // len(items) if items else None, **_hours_range(sum(_hours(it) for it in items))}


# ---------------------------------------------------------------- executive summary
# What a director reads first: the verdict, the risk, the effort in days, what the risks mean for the
# business, and the plan. Built from the same numbers as the assessment, in plain words.

THEMES = [
    ("numbers", "Numbers and calculations", "Números e cálculos",
     "Totals, averages and rounding can come out different after the move.",
     "Totais, médias e arredondamentos podem sair diferentes depois da troca.",
     {"int_div", "int_div_literal", "div_to_typed", "decimal_default", "decimal_unbounded", "mysql_div_scale", "sum_div",
      "round_float", "db2_decimal", "tsql_float", "tsql_avg_int", "mysql_text_number", "group_by_any", "group_by_missing"}),
    ("text", "Text matching, ordering and grouping", "Comparação, ordem e agrupamento de texto",
     "Filters, groupings and sort orders on text can return different rows.",
     "Filtros, agrupamentos e ordenações em texto podem devolver linhas diferentes.",
     {"like_case", "like_case_warn", "collation_eq", "regexp_group", "db2_char", "nulls_order", "array_agg_order",
      "array_agg_order_multi", "substr_zero", "tsql_len", "tsql_plus_concat", "oracle_empty", "oracle_concat_null", "substr_negative",
      "substr_negative_expr", "instr_occurrence", "oracle_empty_target", "tsql_plus_unsure", "regex_case", "regex_anchor",
      "array_contains_all", "array_agg_limit", "array_agg_nulls"}),
    ("types", "Dates, JSON and data types", "Datas, JSON e tipos de dado",
     "Dates, JSON and conversions behave differently: some queries can fail or return empty values.",
     "Datas, JSON e conversões se comportam diferente: algumas consultas podem falhar ou devolver vazio.",
     {"cast_json", "cast_strict_to_lenient", "cast_lenient_to_strict", "json_extract", "json_scalar", "map_subscript",
      "array_index", "datetime_pattern", "timezone", "datediff_version", "db2_days", "db2_duration", "td_date_int", "db2_cast_fn", "dow", "tsql_datediff", "tsql_datediff_day", "date_plus_int",
      "tsql_convert", "tsql_style", "tsql_date_text", "oracle_date_minus", "oracle_date_minus_unsure", "oracle_date_plus", "oracle_date_math", "format_lost",
      "safe_cast", "now", "td_format", "td_today"}),
    ("functions", "Functions without a direct equivalent", "Funções sem equivalente direto",
     "Some functions were rewritten or do not exist on the new engine; an engineer confirms each one.",
     "Algumas funções foram reescritas ou não existem no banco novo; um engenheiro confere cada uma.",
     {"unknown_function", "passthrough_function", "rewritten_function", "approx", "explode_emulated", "ordinality", "tablesample",
      "missing_function", "missing_construct", "flatten"}),
    ("structure", "Objects and dependencies", "Objetos e dependências",
     "Names, duplicates and dependencies between objects that need a decision.",
     "Nomes, duplicados e dependências entre objetos que pedem uma decisão.",
     {"ctas", "dup_view", "catalog_prefix", "cycle", "not_portable", "db2_dummy", "db2_isolation", "oracle_dual", "oracle_outer_join", "rownum_limit", "rownum",
      "lateral_view", "insert_partition", "connect_by", "connect_by_order", "helper_column", "td_sample"}),
    ("procedural", "Procedures, scripts and programs", "Procedures, scripts e programas",
     "Procedural logic is rewritten by hand: it is where most of the effort goes.",
     "A lógica procedural é reescrita à mão: é onde vai a maior parte do esforço.",
     {"procedural", "bteq", "cobol_sqlcode", "cobol_precompiler", "cobol_cursor_clause", "cobol_host_vars", "cobol_into",
      "cobol_blocks", "py_dataframe", "py_catalog", "py_fstring", "py_nosql"}),
    ("unreadable", "Code the converter could not read", "Código que o conversor não conseguiu ler",
     "Outside the automatic part: rewritten or fixed by hand before anything else.",
     "Fica fora da parte automática: é reescrito ou corrigido à mão antes do resto.",
     {"parse_error", "unsupported", "invalid_syntax", "engine_refused", "py_syntax", "cobol_none"}),
]
HOURS_PER_DAY = 6


def _hours_by_status(items):
    out = {"auto": 0.0, "review": 0.0, "unverified": 0.0, "manual": 0.0}
    for it in items:
        x = _status(it)
        out["auto" if x in ("clean", "fixed") else "review" if x in ("warning", "command") else x if x == "unverified" else "manual"] += _hours(it)
    return out


def _name(d):
    return "PySpark" if d == PYSPARK else "SAP ABAP" if d in SAP else LEGACY.get(d) or DIALECTS.get(d, d)


def executive(items, summary, per_file=None, inputs=None, src="", dst="", lang="en"):
    """The first page of the report: verdict, risk, effort, themes and plan. Plain data; the page and the
    Markdown lay it out."""
    pt = lang == "pt"
    W = (lambda en, ptx: ptx if pt else en)
    n = summary.get("statements") or 0
    ready, manual, auto, unverified = summary.get("readiness") or 0, summary["manual"], summary["auto"], summary["unverified"]
    share_manual = manual / n if n else 0
    converted = (auto + 0.5 * (summary["review"] + unverified)) / n if n else 1  # to check and not verified: half way
    risk = "low" if ready >= 85 and share_manual < 0.02 else "medium" if converted >= 0.5 and share_manual < 0.15 else "high"
    low, high = (math.ceil(summary[k] / HOURS_PER_DAY * 2) / 2 for k in ("hours_low", "hours_high"))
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
        h, d = _span(summary["hours_low"], summary["hours_high"], lang), _span(low, high, lang)
        where = _hours_range(split["manual"])
        w = _span(where["hours_low"], where["hours_high"], lang)
        headline = W(
            f"{auto} of {n} statements converted from {src} to {dst} and passed the check with nothing to review ({ready}%). "
            f"Estimate for the rest: {h} engineering hours ({d} working days)" + (f", {w} h of them in the {len(heavy)} file(s) that need manual work" if heavy else "")
            + ".",
            f"{auto} de {n} comandos foram convertidos de {src} para {dst} e passaram na verificação sem nada a conferir ({ready}%). "
            f"Estimativa para o resto: {h} horas de engenharia ({d} dias úteis)" + (f", {w} h delas nos {len(heavy)} arquivo(s) que precisam de trabalho manual" if heavy else "")
            + ".")
    why = {
        "low": W("Almost everything converts with no or light checking; the remaining work is review.",
                 "Quase tudo converte sem conferência ou com conferência leve; o que sobra é revisão."),
        "unverified": W(f"This route has no rules tested end to end, so nothing here counts as ready: have an engineer check every statement on {dst}.",
                        f"Esta rota não tem regras testadas de ponta a ponta, então nada aqui conta como pronto: um engenheiro precisa conferir cada comando no {dst}."),
        "medium": W("Most of the code converts, but a part changes behaviour or needs rewriting: plan review time and compare the fingerprints before cut-over.",
                    "A maior parte converte, mas uma parte muda de comportamento ou precisa ser reescrita: reserve tempo de revisão e compare as impressões digitais antes da virada."),
        "high": W("A large share needs manual work or could not be read: treat it as a project with its own plan, starting with the hardest files.",
                  "Uma parte grande precisa de trabalho manual ou não pôde ser lida: trate como um projeto com plano próprio, começando pelos arquivos mais difíceis."),
    }["unverified" if risk == "medium" and unverified > n / 2 else risk]
    ins = len(inputs or [])
    phases = [
        {"name": W("Review the converted code", "Revisar o código convertido"),
         "detail": W(f"{auto} statement(s) passed the check, {summary['review']} to check and {unverified} not verified.",
                     f"{auto} comando(s) passaram na verificação, {summary['review']} a conferir e {unverified} não verificados."),
         **_hours_range(split["auto"] + split["review"] + split["unverified"])},
        {"name": W("Rewrite what needs manual work", "Reescrever o que precisa de trabalho manual"),
         "detail": W(f"{manual} statement(s): procedures, unreadable code and constructs with no equivalent.",
                     f"{manual} comando(s): procedures, código ilegível e construções sem equivalente."),
         **_hours_range(split["manual"])},
        {"name": W("Copy the data", "Copiar os dados"),
         "detail": W(f"{ins} source table(s), with the generated copy kit. Time depends on data volume.",
                     f"{ins} tabela(s) de origem, com o kit de cópia gerado. O tempo depende do volume de dados."),
         "hours": None},
        {"name": W("Compare fingerprints", "Comparar impressões digitais"),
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
    return {"risk": risk, "risk_label": risk_word, "why": why, "headline": headline, "days_low": low, "days_high": high, "hours_split": {k: round(v, 1) for k, v in split.items()},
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
        h = _span(ph["hours_low"], ph["hours_high"], lang) if ph["hours"] is not None else ""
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
    return json.dumps({"engine": ENGINE_VERSION, "source": chosen["source"], "target": chosen["target"], "level": chosen["level"], "executive": ex,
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
    # {{ macro() }} after a table reads as an alias but may write a whole WHERE: no AS that the model did not have
    bare = re.sub(r"\bAS\s+([\"`\[]?(__jinja_\d+__))", lambda m: m.group(0) if re.search(rf"\bas\s+[\"`\[]?{m.group(2)}", query, re.I) else m.group(1),
                  it["select_sql"], flags=re.I)
    out = _unmask(bare, tags)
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
                                                                    "auto": 0, "review": 0, "unverified": 0, "manual": 1 if m["status"] == "manual" else 0,
                                                                    "readiness": 0 if m["status"] == "manual" else None,
                                                                    **_hours_range(EFFORT["error"] if m["status"] == "manual" else 0.0)}
            if m["kept"] and m["status"] == "clean":
                nums = _numbers([])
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
            review = min(sum(1 for x in fs if x["level"] == "warning"), cnt["macros"])
            passed = cnt["macros"] - review if status != "unverified" else 0
            counts = {k: sum(1 for x in fs if x["level"] == k) for k in ("error", "warning", "fixed", "info")}
            per_file.append({"path": path, "kind": "macro", "counts": counts, "status": status, "findings": todo,
                             "statements": cnt["macros"], "auto": passed, "review": review, "unverified": cnt["macros"] - review - passed, "manual": 0,
                             "readiness": 100 * passed // cnt["macros"] if cnt["macros"] else None,
                             **_hours_range(review * EFFORT["warning"] + (cnt["macros"] - review - passed) * EFFORT["unverified"])})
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
    nums = _numbers(summary_items)
    nums.update(_hours_range(sum(p["hours"] for p in per_file)))
    counts = {k: sum(p["counts"].get(k, 0) for p in per_file) for k in ("error", "warning", "fixed", "info")}
    report = _dbt_report(per_file, pname, src, dst, adapter, nums, lang)
    out.append({"path": "shiftproof_report.md", "content": report})
    order = {"error": 0, "procedure": 1, "warning": 2, "unverified": 3, "fixed": 4, "clean": 5}
    per_file.sort(key=lambda x: (order.get(x["status"], 5), -x["hours"], x["path"]))
    inputs = _dbt_inputs(files, models, all_items)
    summary = dict(nums, files=len(per_file), counts=counts, models=sum(1 for p in per_file if p["kind"] == "model"),
                   macros=sum(p["statements"] for p in per_file if p["kind"] == "macro"))
    ex = executive(all_items, summary, per_file, inputs, DIALECTS.get(src, src), DIALECTS.get(dst, dst), lang)
    return json.dumps({"engine": ENGINE_VERSION, "source": src, "target": dst, "level": level(src, dst), "output": "dbt_project", "outputs": ["dbt_project"], "executive": ex,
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
    ready, h = "-" if nums["readiness"] is None else f"{nums['readiness']}%", _span(nums["hours_low"], nums["hours_high"], lang)
    L.append((f"{m} modelos, {mm} macros. Passaram na verificação sem nada a conferir: {ready} dos modelos. Trabalho restante, em estimativa: {h} h."
              if pt else f"{m} models, {mm} macros. Passed the check with nothing to review: {ready} of the models. Work left, as an estimate: {h} h."))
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
           "check": "Then compare the fingerprints: `python cli.py verify` with `shiftproof_checks.sql`. The copy itself already compares the row counts.",
           "edit": "Edit `tables.txt` to add or remove tables. Placeholders in angle brackets (<role>) are yours to fill.",
           "snow": "Snowflake reads files through a stage: create it once with `CREATE STAGE shiftproof_stage URL = '{loc}' STORAGE_INTEGRATION = <integration>;` and `CREATE FILE FORMAT shiftproof_parquet TYPE = PARQUET;`."},
    "pt": {"title": "Copiar os dados", "tables": "{n} tabela(s) que o código lê e não cria",
           "native": "Rota nativa em lote: descarrega em Parquet em `{loc}` e depois carrega. A mais rápida para tabelas grandes.",
           "s1": "1. Rode o `01_unload_{src}.sql` no {sname}.", "s2": "2. Rode o `02_load_{dst}.sql` no {dname}.",
           "generic": "Cópia direta da sua máquina (qualquer par de bancos, ideal até alguns milhões de linhas por tabela):",
           "check": "Depois, compare as impressões digitais: `python cli.py verify` com o `shiftproof_checks.sql`. A cópia já compara o total de linhas.",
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

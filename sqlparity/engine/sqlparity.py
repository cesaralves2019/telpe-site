"""SQLParity engine: move SQL between data engines (Athena, Spark, Databricks, Snowflake, BigQuery, ...)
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
import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ErrorLevel, ParseError, TokenError
from sqlglot.tokens import Tokenizer, TokenType

ENGINE_VERSION = "1.0.0"

DIALECTS = {
    "athena": "Amazon Athena", "presto": "Presto", "trino": "Trino", "spark": "Spark SQL",
    "databricks": "Databricks", "hive": "Hive", "bigquery": "BigQuery", "snowflake": "Snowflake",
    "redshift": "Amazon Redshift", "postgres": "PostgreSQL", "mysql": "MySQL", "tsql": "SQL Server",
    "oracle": "Oracle", "duckdb": "DuckDB", "clickhouse": "ClickHouse", "sqlite": "SQLite",
}
PYSPARK = "pyspark"  # source only: a PySpark / AWS Glue job script; its SQL is Spark SQL

FAMILY = {"athena": "presto", "presto": "presto", "trino": "presto",
          "spark": "spark", "databricks": "spark", "hive": "spark"}
# A value that cannot be converted fails the query here (others give NULL by default).
STRICT_CAST = {"athena", "presto", "trino", "postgres", "redshift", "bigquery", "snowflake", "duckdb",
               "tsql", "oracle", "clickhouse"}

OUTPUTS = {
    "sql": "SQL script",
    "dbt": "dbt models",
    "glue": "AWS Glue job",
    "pyspark": "PySpark script",
    "databricks": "Databricks notebook",
    "athena_deploy": "Athena deploy script",
    "parity": "Parity checks",
}


def outputs_for(target):
    out = ["sql", "dbt"]
    if FAMILY.get(target) == "spark":
        out = ["glue", "pyspark", "databricks"] + out if target != "hive" else ["glue", "pyspark"] + out
    if target == "athena":
        out = ["athena_deploy"] + out
    return out + ["parity"]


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
    "parse_error": ("error", "Could not read this statement as {src} SQL: {detail}",
                    "Não foi possível ler este comando como SQL de {src}: {detail}"),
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
        self.src, self.dst = src, dst
        self.sname, self.dname = DIALECTS.get(src, src), DIALECTS.get(dst, dst)
        self.S, self.D = Dialect.get_or_raise(src), Dialect.get_or_raise(dst)
        self.cross = fam(src) != fam(dst)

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

def split_statements(text, dialect):
    """Split on top-level semicolons with sqlglot's tokenizer, so semicolons inside strings and
    comments are safe. Returns a list of (start_line, statement_text)."""
    try:
        tokens = Tokenizer(dialect=dialect).tokenize(text)
    except TokenError:
        return [(1, text.strip())] if text.strip() else []
    out, start = [], 0
    for tok in tokens:
        if tok.token_type == TokenType.SEMICOLON:
            out.append((start, tok.start))
            start = tok.end + 1
    out.append((start, len(text)))
    result = []
    for a, b in out:
        chunk = text[a:b]
        if chunk.strip() and re.search(r"\w", re.sub(r"--[^\n]*|/\*.*?\*/", "", chunk, flags=re.S)):
            lead = len(chunk) - len(chunk.lstrip())
            result.append((text.count("\n", 0, a + lead) + 1, chunk.strip()))
    return result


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


def _rewrite(tree, c, findings, flags):
    S, D = c.S, c.D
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
            real = any((isinstance(x, exp.Literal) and not x.is_string and not re.fullmatch(r"\d+", x.this))
                       or (isinstance(x, exp.Cast) and x.to.is_type(*exp.DataType.REAL_TYPES)) for x in (l, r))
            if ints:
                findings.append(c.f("int_div_literal", expr=_short(d, c.src)))
                d.replace(exp.IntDiv(this=l.copy(), expression=r.copy()))
            elif not real:
                findings.append(c.f("int_div", expr=_short(d, c.src)))
    elif not S.TYPED_DIVISION and D.TYPED_DIVISION and tree.find(exp.Div):
        flags.add("div_to_typed")  # sqlglot casts one side; say so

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
                if before != after:
                    findings.append(c.f("datetime_pattern", before=before, after=after))


def _generate(node, c, pretty=True):
    g = c.D.generator(pretty=pretty, unsupported_level=ErrorLevel.IGNORE)
    sql = g.generate(node)
    return sql, list(dict.fromkeys(g.unsupported_messages))


def _anonymous_names(tree):
    return list(dict.fromkeys(fn.name.lower() for fn in tree.find_all(exp.Anonymous)))


# ---------------------------------------------------------------- one statement

def convert_statement(text, index, c, name_hint=None):
    findings, flags = [], set()
    try:
        tree = sqlglot.parse_one(text, read=c.src)
    except (ParseError, TokenError) as e:
        detail = str(e).split("\n")[0][:200]
        return {"name": name_hint or f"query_{index}", "kind": "error", "source": text, "target_sql": "", "select_sql": "",
                "deps": [], "findings": [c.f("parse_error", detail=detail)], "error": detail}
    if tree is None:
        return None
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
        if kind == "table" and tree.args.get("properties") is not None and c.cross:
            findings.append(c.f("ctas"))
            tree.set("properties", None)
        if body is None:
            msg = "CREATE without AS SELECT"
            return {"name": name, "kind": "error", "source": text, "target_sql": "", "select_sql": "", "deps": [],
                    "findings": [c.f("parse_error", detail=msg)], "error": msg}
    elif not name_hint:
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
    if "datediff" in flags and c.dst in ("spark", "hive"):
        findings.append(c.f("datediff_version"))
    if re.search(r"\bNULLS\s+(LAST|FIRST)\b", select_sql, re.I) and not re.search(r"\bNULLS\s+(LAST|FIRST)\b", text, re.I):
        findings.append(c.f("nulls_order"))

    # functions the target may not have
    try:
        out_tree = sqlglot.parse_one(select_sql, read=c.dst)
        out_unknown = _anonymous_names(out_tree)
    except Exception:
        out_unknown = []
    for n in out_unknown:
        if fam(c.dst) == "spark":
            if n in SPARK_BUILTINS:
                continue
            hint = UNKNOWN_HINTS.get(n)
            f = c.f("unknown_function", name=n, hint=f"Suggested: {hint}." if hint else "Register a UDF with the same name or rewrite the expression.")
            f["pt"] = T["unknown_function"][2].format(name=n, dst=c.dname, hint=(f"Sugestão: {hint}." if hint else "Registre uma UDF com o mesmo nome ou reescreva a expressão."))
            findings.append(f)
        elif c.cross and n in src_unknown:
            findings.append(c.f("passthrough_function", name=n))

    ctes = {x.alias_or_name.lower() for x in body.find_all(exp.CTE)}
    deps = []
    for t in body.find_all(exp.Table):
        tn = _table_name(t)
        if tn and tn.lower() not in ctes and tn not in deps:
            deps.append(tn)
    return {"name": name, "kind": kind, "source": text, "target_sql": target_sql, "select_sql": select_sql,
            "deps": deps, "findings": findings, "error": None}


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
    fmt = opts.get("output") or outputs_for(c.dst)[0]
    if fmt not in outputs_for(c.dst):
        fmt = outputs_for(c.dst)[0]
    by = {it["name"]: it for it in items}
    head = f"generated by SQLParity {ENGINE_VERSION} (https://telpe.ai/sqlparity/) from {c.sname} to {c.dname}"
    files = []

    if fmt == "sql":
        parts = [f"-- SQL for {c.dname}, {head}", "-- Statements are in dependency order.", ""]
        for n in order:
            it = by[n]
            sql = it["target_sql"]
            if it["kind"] == "query" and it.get("from_py"):
                sql, _ = _generate(exp.Create(this=exp.to_table(_short_name(n)), kind="VIEW", expression=sqlglot.parse_one(it["select_sql"], read=c.dst), replace=True), c)
            parts += [f"-- {n}", sql + ";", ""]
        files.append({"path": f"sqlparity_{c.dst}.sql", "content": "\n".join(parts)})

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
            tree = sqlglot.parse_one(it["select_sql"], read=c.dst)
            ctes = {x.alias_or_name.lower() for x in tree.find_all(exp.CTE)}
            for t in list(tree.find_all(exp.Table)):
                tn = _table_name(t)
                if not tn or tn.lower() in ctes:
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

    elif fmt in ("glue", "pyspark"):
        files.append({"path": "sqlparity_glue_job.py" if fmt == "glue" else "sqlparity_job.py",
                      "content": _spark_script(items, order, deps, c, opts, glue=(fmt == "glue"), head=head)})

    elif fmt == "databricks":
        cells = [f"-- Databricks notebook source\n-- MAGIC %md\n-- MAGIC Views {head}. Run top to bottom: each cell builds one view, in dependency order."]
        for n in order:
            it = by[n]
            sql = it["target_sql"]
            if it["kind"] == "query":
                sql, _ = _generate(exp.Create(this=exp.to_table(_short_name(n)), kind="VIEW", replace=True,
                                              expression=sqlglot.parse_one(it["select_sql"], read=c.dst)), c)
            cells.append(f"-- {n}\n{sql}")
        files.append({"path": "sqlparity_notebook.sql", "content": "\n\n-- COMMAND ----------\n\n".join(cells) + "\n"})

    elif fmt == "athena_deploy":
        lines = [f"# Creates the views in Amazon Athena, {head}", "# Usage: python sqlparity_athena_deploy.py --workgroup primary --output s3://your-bucket/athena-results/",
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
        files.append({"path": "sqlparity_athena_deploy.py", "content": "\n".join(lines)})
    elif fmt == "parity":
        files.append({"path": "sqlparity_checks.sql", "content": parity_checks(items, order, c, head)})

    if fmt in ("sql", "databricks", "athena_deploy", "parity"):
        for f in files:
            for it in items:
                for key, expr in it.get("placeholders") or []:
                    f["content"] = re.sub(r"[`\"\[]?" + re.escape(key) + r"[`\"\]]?", "{{ " + expr + " }}", f["content"])
    return fmt, files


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
        proj.append(exp.alias_(exp.Count(this=exp.Distinct(expressions=[ident.copy()])), f"{safe}__distinct"))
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
            src_q, cols = fingerprint(n, it["select_sql"], it["kind"], c.dst, c.src)
            dst_q, _ = fingerprint(n, it["select_sql"], it["kind"], c.dst, c.dst)
        except Exception as e:  # pragma: no cover
            L += [f"-- {n}: could not build a fingerprint ({str(e)[:80]})", ""]
            continue
        note = "" if cols else "  (SELECT * or no named columns: row count only)"
        L += [f"-- ==== {n}{note}", f"-- on {c.sname}:", src_q + ";", "", f"-- on {c.dname}:", dst_q + ";", ""]
    return "\n".join(L)


REPORT_WORDS = {
    "en": {"head": "SQLParity report", "summary": "{n} statement(s) · {error} error · {warning} to check · {fixed} fixed · {info} notes",
           "line": "line", "ok": "converted as is",
           "error": "error", "warning": "check", "fixed": "fixed", "info": "note"},
    "pt": {"head": "Relatório do SQLParity", "summary": "{n} instrução(ões) · {error} erro · {warning} a conferir · {fixed} corrigido · {info} notas",
           "line": "linha", "ok": "convertido como está",
           "error": "erro", "warning": "conferir", "fixed": "corrigido", "info": "nota"},
}


def report_markdown(result, lang="en"):
    """The migration report as Markdown (for tickets, pull requests and CI summaries)."""
    r = json.loads(result) if isinstance(result, str) else result
    lang = lang if lang in REPORT_WORDS else "en"
    w = REPORT_WORDS[lang]
    icon = {"error": "🔴", "warning": "🟠", "fixed": "🟢", "info": "🔵"}
    src, dst = DIALECTS.get(r["source"], r["source"]), DIALECTS.get(r["target"], r["target"])
    if r["source"] == PYSPARK:
        src = "PySpark"
    L = [f"## {w['head']}: {src} → {dst}", "", w["summary"].format(n=len(r["items"]), **r["counts"]), ""]
    for f in r["batch_findings"]:
        L.append(f"- {icon[f['level']]} {f[lang]}")
    if r["batch_findings"]:
        L.append("")
    for it in r["items"]:
        L.append(f"### `{it['name']}` ({w['line']} {it['line']})")
        if not it["findings"]:
            L.append("- ✅ " + w["ok"])
        for f in sorted(it["findings"], key=lambda f: ["error", "warning", "fixed", "info"].index(f["level"])):
            L.append(f"- {icon[f['level']]} **{w[f['level']]}**: {f[lang]}")
        L.append("")
    return "\n".join(L)


def _spark_script(items, order, deps, c, opts, glue, head):
    mode = opts.get("mode", "materialize")
    target_db = (opts.get("target_db") or "").strip() or "analytics"
    s3 = (opts.get("s3_path") or "").strip().rstrip("/") or "s3://your-bucket/warehouse"
    by = {it["name"]: it for it in items}
    L = [f"# {'AWS Glue PySpark job' if glue else 'PySpark job'} {head}.",
         f"# Target: {'AWS Glue 4.0+ (Spark 3.3+)' if glue else 'Spark 3.3+ (spark-submit, EMR, Dataproc, Kubernetes)'}. Review the migration report before running in production.",
         "import sys", ""]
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
              'spark = SparkSession.builder.appName("sqlparity").enableHiveSupport().getOrCreate()',
              "TARGET_DATABASE = args.target_database", 'TARGET_PATH = args.target_path.rstrip("/")', ""]
    L += ['# Keep timestamps on the same clock as the source engine.', 'spark.conf.set("spark.sql.session.timeZone", "UTC")', ""]
    temp = {n: _temp_name(n) for n in order}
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


# ---------------------------------------------------------------- entry point

def convert(text, options_json="{}"):
    opts = json.loads(options_json or "{}")
    src = opts.get("source") or "athena"
    dst = opts.get("target") or "spark"
    if dst not in DIALECTS:
        dst = "spark"
    from_py = src == PYSPARK
    c = Ctx("spark" if from_py else (src if src in DIALECTS else "athena"), dst)
    if from_py:
        c.sname = "PySpark (Spark SQL)"
    limit = int(opts.get("limit") or 0)
    batch_findings = []

    if from_py:
        stmts, notes = extract_pyspark(text or "")
        for code, kw in notes:
            batch_findings.append(c.f(code, **kw))
        raw = [(line, s, name, ph) for line, name, s, ph in stmts]
    else:
        raw = [(line, s, None, []) for line, s in split_statements(text or "", c.src)]

    total = len(raw)
    truncated = bool(limit and total > limit)
    raw = raw[:limit] if truncated else raw

    items, seen = [], {}
    for i, (line, s, name, ph) in enumerate(raw, 1):
        it = convert_statement(s, i, c, name_hint=name)
        if it is None:
            continue
        it["line"] = line
        if ph:
            it["placeholders"] = ph
            it["findings"].insert(0, c.f("py_fstring", vars=", ".join("{" + p[1] + "}" for p in ph)))
        if from_py:
            it["from_py"] = True
        key = it["name"].lower()
        if key in seen and it["kind"] != "error":
            batch_findings.append(c.f("dup_view", name=it["name"]))
            items[seen[key]]["superseded"] = True
        seen[key] = len(items)
        items.append(it)
    items = [it for it in items if not it.get("superseded")]
    live = [it for it in items if it["kind"] != "error"]
    order, deps = _order(live, c, batch_findings) if live else ([], {})
    fmt, files = build_outputs(live, order, deps, c, opts) if live else (opts.get("output"), [])
    if from_py:
        for it in items:  # show f-string placeholders as they were written
            if it.get("placeholders"):
                it["target_sql"] = _restore_placeholders(it["target_sql"], it["placeholders"])
    counts = {"error": 0, "warning": 0, "fixed": 0, "info": 0}
    for f in [f for it in items for f in it["findings"]] + batch_findings:
        counts[f["level"]] += 1
    return json.dumps({
        "engine": ENGINE_VERSION, "sqlglot": sqlglot.__version__,
        "source": src, "target": dst, "output": fmt, "outputs": outputs_for(dst),
        "items": items, "order": order, "deps": deps, "batch_findings": batch_findings,
        "files": files, "counts": counts, "total_statements": total, "truncated": truncated,
    })


def meta():
    return json.dumps({"dialects": DIALECTS, "outputs": OUTPUTS,
                       "outputs_for": {d: outputs_for(d) for d in DIALECTS}, "engine": ENGINE_VERSION})

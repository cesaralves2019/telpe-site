"""SparkPort engine: Athena / Presto / Trino SQL -> Spark SQL and an AWS Glue PySpark job.

Runs in the browser (Pyodide) and in plain CPython for the tests. The parsing and the base
dialect translation come from sqlglot; this module adds what a migration needs on top:
fixes for the differences sqlglot leaves as they are, a risk report per view (what can give a
different answer in Spark even when the query runs), the order in which views depend on each
other, and a ready-to-run Glue job.

Entry point: convert(sql_text, options_json) -> JSON string.
"""
from __future__ import annotations

import json
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import Tokenizer, TokenType

ENGINE_VERSION = "1.0.0"
READ = "athena"
WRITE = "spark"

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

# Athena/Presto functions with no Spark built-in of the same name, and what to use instead.
UNKNOWN_HINTS = {
    "histogram": "map_from_entries(transform(array_distinct(collect_list(x)), ...)) with a GROUP BY, or a groupBy().count() step",
    "checksum": "no equivalent; for a table fingerprint use sum(xxhash64(col)) or sha2(concat_ws(...), 256)",
    "approx_set": "hll_sketch_agg(x) (Spark 3.5+)",
    "merge": "hll_union_agg(sketch) (Spark 3.5+)",
    "cardinality": "size(x)",
    "to_iso8601": "date_format(x, \"yyyy-MM-dd'T'HH:mm:ss.SSSXXX\")",
    "date_parse": "to_timestamp(s, 'java pattern')",
    "normalize": "no built-in; use a Python UDF with unicodedata.normalize",
    "levenshtein_distance": "levenshtein(a, b)",
    "word_stem": "no built-in; use a UDF",
    "json_extract": "get_json_object(j, path)",
    "json_size": "json_array_length(j) for arrays, or size(from_json(...))",
    "to_utf8": "encode(s, 'UTF-8')",
    "from_utf8": "decode(b, 'UTF-8')",
    "url_extract_path": "parse_url(u, 'PATH')",
    "url_extract_protocol": "parse_url(u, 'PROTOCOL')",
    "url_extract_query": "parse_url(u, 'QUERY')",
    "url_extract_fragment": "parse_url(u, 'REF')",
    "url_extract_port": "cast(regexp_extract(parse_url(u, 'AUTHORITY'), ':(\\\\d+)$', 1) as int)",
    "st_point": "no built-in geospatial functions in Spark; use Apache Sedona on Glue",
    "st_contains": "no built-in geospatial functions in Spark; use Apache Sedona on Glue",
    "st_distance": "no built-in geospatial functions in Spark; use Apache Sedona on Glue",
    "st_geometryfromtext": "no built-in geospatial functions in Spark; use Apache Sedona on Glue",
}

URL_PART = {"url_extract_host": "HOST", "url_extract_path": "PATH", "url_extract_protocol": "PROTOCOL",
            "url_extract_query": "QUERY", "url_extract_fragment": "REF"}

T = {
    # code: (level, english, portuguese)
    "parse_error": ("error",
                    "Could not parse this statement as Athena SQL: {detail}",
                    "Não foi possível ler este comando como SQL do Athena: {detail}"),
    "int_div_literal": ("fixed",
                        "Integer division {expr}: Athena truncates it, Spark would return a decimal. Rewritten as DIV.",
                        "Divisão inteira {expr}: o Athena trunca, o Spark devolveria decimal. Reescrita com DIV."),
    "int_div": ("warning",
                "Division {expr}: if both sides are integers, Athena truncates (7/2 = 3) but Spark returns 3.5. "
                "Use `a DIV b` (or CAST to DOUBLE on purpose). Division by zero fails in Athena and gives NULL in Spark.",
                "Divisão {expr}: se os dois lados forem inteiros, o Athena trunca (7/2 = 3) e o Spark devolve 3,5. "
                "Use `a DIV b` (ou CAST para DOUBLE de propósito). Divisão por zero dá erro no Athena e NULL no Spark."),
    "nulls_order": ("fixed",
                    "ORDER BY: Athena puts NULLs last by default and Spark puts them first. Added NULLS LAST / NULLS FIRST to keep Athena's order.",
                    "ORDER BY: o Athena põe os NULL no fim e o Spark no começo. Acrescentado NULLS LAST / NULLS FIRST para manter a ordem do Athena."),
    "array_agg_order": ("fixed",
                        "array_agg(... ORDER BY ...): Spark's collect_list ignores ORDER BY. Rewritten to sort a list of structs so the order is kept.",
                        "array_agg(... ORDER BY ...): o collect_list do Spark ignora o ORDER BY. Reescrito ordenando uma lista de structs para manter a ordem."),
    "array_agg_order_multi": ("warning",
                              "array_agg(... ORDER BY ...) with several sort keys: Spark's collect_list has no order. Sort the input first or use array_sort with a comparator.",
                              "array_agg(... ORDER BY ...) com várias chaves: o collect_list do Spark não tem ordem. Ordene antes ou use array_sort com comparador."),
    "catalog_prefix": ("fixed",
                       "Removed the Athena catalog prefix from {name}: Glue reads the Data Catalog database directly.",
                       "Retirado o prefixo de catálogo do Athena em {name}: o Glue lê o banco do Data Catalog direto."),
    "unknown_function": ("warning",
                         "{name}() is not a Spark built-in. {hint}",
                         "{name}() não existe no Spark. {hint}"),
    "rewritten_function": ("fixed",
                           "{name}() has no Spark equivalent by that name. Rewritten as {target}.",
                           "{name}() não existe no Spark com esse nome. Reescrita como {target}."),
    "cast_semantics": ("info",
                       "CAST: a value that cannot be converted fails the whole query in Athena, but becomes NULL in Spark with Glue's default settings. "
                       "Rows that would have failed will pass silently. Compare row counts and NULL counts after the first run.",
                       "CAST: um valor que não converte derruba a consulta no Athena, mas vira NULL no Spark com a configuração padrão do Glue. "
                       "Linhas que dariam erro passam em silêncio. Compare contagens de linhas e de NULL depois da primeira execução."),
    "array_index": ("fixed",
                    "Array subscript: Athena arrays start at 1, Spark at 0. Indexes were shifted.",
                    "Índice de array: no Athena começa em 1, no Spark em 0. Os índices foram ajustados."),
    "map_subscript": ("info",
                      "Map lookup m[key]: Athena fails when the key is missing, Spark returns NULL.",
                      "Busca em map m[chave]: o Athena dá erro quando a chave não existe, o Spark devolve NULL."),
    "ordinality": ("warning",
                   "UNNEST ... WITH ORDINALITY became posexplode: the position {col} is 1-based in Athena and 0-based in Spark. Use {col} + 1 where the value matters.",
                   "UNNEST ... WITH ORDINALITY virou posexplode: a posição {col} começa em 1 no Athena e em 0 no Spark. Use {col} + 1 onde o valor importa."),
    "regexp_group": ("fixed",
                     "regexp_extract without a group: Athena returns the whole match, Spark returns group 1 by default. Group 0 was made explicit.",
                     "regexp_extract sem grupo: o Athena devolve o trecho inteiro, o Spark devolve o grupo 1 por padrão. O grupo 0 foi explicitado."),
    "datetime_pattern": ("info",
                         "Date pattern converted from Athena's style to Spark's: {before} became {after}. Check it against a few real values.",
                         "Formato de data convertido do estilo do Athena para o do Spark: {before} virou {after}. Confira com alguns valores reais."),
    "json_extract": ("warning",
                     "json_extract became get_json_object: for string values Athena returns JSON with quotes (\"abc\") and Spark returns the bare text (abc).",
                     "json_extract virou get_json_object: para textos o Athena devolve JSON com aspas (\"abc\") e o Spark devolve o texto puro (abc)."),
    "cast_json": ("warning",
                  "CAST(... AS JSON) became to_json(): Spark's to_json only accepts structs, maps and arrays. For a plain value, wrap it or keep it as a string.",
                  "CAST(... AS JSON) virou to_json(): o to_json do Spark só aceita struct, map e array. Para valor simples, embrulhe ou mantenha como texto."),
    "timezone": ("info",
                 "Time zone handling: Spark has no TIMESTAMP WITH TIME ZONE. Values are converted with from_utc_timestamp; the job sets the session time zone to UTC like Athena.",
                 "Fuso horário: o Spark não tem TIMESTAMP WITH TIME ZONE. Os valores são convertidos com from_utc_timestamp; o job fixa o fuso da sessão em UTC como no Athena."),
    "approx": ("info",
               "{name}: approximate functions use different algorithms in Spark, so results can differ slightly from Athena.",
               "{name}: funções aproximadas usam algoritmos diferentes no Spark, então o resultado pode variar um pouco em relação ao Athena."),
    "datediff_version": ("info",
                         "DATEDIFF(unit, start, end) needs Spark 3.3 or newer (AWS Glue 4.0+).",
                         "DATEDIFF(unidade, início, fim) precisa do Spark 3.3 ou mais novo (AWS Glue 4.0+)."),
    "tablesample": ("info",
                    "TABLESAMPLE returns a different random sample in Spark.",
                    "TABLESAMPLE devolve outra amostra aleatória no Spark."),
    "not_a_view": ("info",
                   "Not a CREATE VIEW: converted as a query named {name}.",
                   "Não é um CREATE VIEW: convertido como a consulta {name}."),
    "ctas": ("warning",
             "CREATE TABLE AS with Athena table properties: the properties (format, external_location, partitioning) were dropped. The Glue job writes the result instead.",
             "CREATE TABLE AS com propriedades de tabela do Athena: as propriedades (formato, external_location, partição) foram retiradas. O job do Glue grava o resultado no lugar."),
    "cycle": ("error",
              "Views depend on each other in a cycle: {names}. Spark cannot build them in order.",
              "As views dependem umas das outras em ciclo: {names}. O Spark não consegue montá-las em ordem."),
    "dup_view": ("warning",
                 "View {name} is defined more than once; the last definition wins.",
                 "A view {name} aparece mais de uma vez; vale a última definição."),
}


def _finding(code, **kw):
    level, en, pt = T[code]
    return {"level": level, "code": code, "en": en.format(**kw), "pt": pt.format(**kw)}


def _short(node, limit=60):
    try:
        s = node.sql(READ)
    except Exception:  # pragma: no cover
        s = str(node)
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ---------------------------------------------------------------- splitting

def split_statements(text):
    """Split on top-level semicolons using sqlglot's tokenizer, so semicolons inside strings and
    comments are safe. Returns a list of (start_line, statement_text)."""
    try:
        tokens = Tokenizer(dialect=READ).tokenize(text)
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
            line = text.count("\n", 0, a + lead) + 1
            result.append((line, chunk.strip()))
    return result


# ---------------------------------------------------------------- rewrites on the Athena tree

def _table_name(t):
    parts = [p for p in (t.args.get("catalog"), t.args.get("db"), t.this) if p is not None]
    return ".".join(p.name for p in parts)


def _rewrite(tree, findings, flags):
    """In-place fixes on the source (Athena) tree before generating Spark SQL."""
    # 1. Athena catalog prefix ("AwsDataCatalog"."db"."t" -> db.t)
    for t in list(tree.find_all(exp.Table)):
        cat = t.args.get("catalog")
        if cat is not None and cat.name.lower() == "awsdatacatalog":
            findings.append(_finding("catalog_prefix", name=_table_name(t)))
            t.set("catalog", None)

    # 2. Integer division
    for d in list(tree.find_all(exp.Div)):
        if not d.args.get("typed"):
            continue
        l, r = d.this, d.expression
        if (isinstance(l, exp.Literal) and isinstance(r, exp.Literal) and not l.is_string and not r.is_string
                and re.fullmatch(r"\d+", l.this) and re.fullmatch(r"\d+", r.this)):
            findings.append(_finding("int_div_literal", expr=_short(d)))
            d.replace(exp.IntDiv(this=l.copy(), expression=r.copy()))
        elif not any(isinstance(x, exp.Literal) and not x.is_string and not re.fullmatch(r"\d+", x.this) for x in (l, r)) \
                and not any(isinstance(x, exp.Cast) and x.to.is_type(*exp.DataType.REAL_TYPES) for x in (l, r)):
            findings.append(_finding("int_div", expr=_short(d)))

    # 3. array_agg(x ORDER BY y) -> sort a list of structs
    for agg in list(tree.find_all(exp.ArrayAgg)):
        order = agg.this if isinstance(agg.this, exp.Order) else None
        if order is None:
            continue
        keys = order.expressions
        value = order.this
        if len(keys) == 1:
            key = keys[0]
            struct = exp.Struct(expressions=[
                exp.PropertyEQ(this=exp.to_identifier("k"), expression=key.this.copy()),
                exp.PropertyEQ(this=exp.to_identifier("v"), expression=value.copy()),
            ])
            sorted_list = exp.Anonymous(this="ARRAY_SORT", expressions=[exp.Anonymous(this="COLLECT_LIST", expressions=[struct])])
            if key.args.get("desc"):
                sorted_list = exp.Anonymous(this="REVERSE", expressions=[sorted_list])
            lam = sqlglot.parse_one("TRANSFORM(a, s -> s.v)", read=WRITE)
            lam.set("this", sorted_list)
            agg.replace(lam)
            findings.append(_finding("array_agg_order"))
        else:
            findings.append(_finding("array_agg_order_multi"))

    # 4. functions without a Spark name
    for fn in list(tree.find_all(exp.Anonymous)):
        name = fn.name.lower()
        args = fn.expressions
        new = None
        if name in URL_PART and len(args) == 1:
            new = exp.ParseUrl(this=args[0].copy(), part_to_extract=exp.Literal.string(URL_PART[name]))
        elif name == "url_extract_parameter" and len(args) == 2:
            new = exp.ParseUrl(this=args[0].copy(), part_to_extract=exp.Literal.string("QUERY"), key=args[1].copy())
        elif name == "map_agg" and len(args) == 2:
            new = sqlglot.parse_one("MAP_FROM_ENTRIES(COLLECT_LIST(STRUCT(k, v)))", read=WRITE)
            st = new.find(exp.Struct)
            st.set("expressions", [args[0].copy(), args[1].copy()])
        elif name == "zip" and len(args) >= 2:
            new = exp.ArraysZip(expressions=[a.copy() for a in args])
        elif name == "geometric_mean" and len(args) == 1:
            new = sqlglot.parse_one("EXP(AVG(LN(x)))", read=WRITE)
            new.find(exp.Column).replace(args[0].copy())
        elif name == "levenshtein_distance" and len(args) == 2:
            new = exp.Levenshtein(this=args[0].copy(), expression=args[1].copy())
        if new is not None:
            findings.append(_finding("rewritten_function", name=fn.name, target=new.sql(WRITE)))
            fn.replace(new)

    # 5. things that are converted but can change answers
    if any(not c.args.get("safe") and not isinstance(c, exp.TryCast) for c in tree.find_all(exp.Cast)
           if not (c.to.is_type(exp.DataType.Type.JSON))):
        flags.add("cast")
    for c in tree.find_all(exp.Cast):
        if c.to.is_type(exp.DataType.Type.JSON):
            findings.append(_finding("cast_json"))
            break
    for b in tree.find_all(exp.Bracket):
        idx = b.expressions[0] if b.expressions else None
        if isinstance(idx, exp.Literal) and idx.is_string:
            flags.add("map_subscript")
        else:
            flags.add("array_index")
    for j in tree.find_all(exp.Unnest):
        if j.args.get("offset") is not None:
            off = j.args["offset"]
            findings.append(_finding("ordinality", col=off.name if hasattr(off, "name") and off.name else "ordinality"))
    for r in tree.find_all(exp.RegexpExtract):
        g = r.args.get("group")
        if g is None or (isinstance(g, exp.Literal) and g.this == "0"):
            flags.add("regexp_group")
    for f in tree.find_all(exp.JSONExtract):
        findings.append(_finding("json_extract"))
        break
    for name, cls in (("approx_distinct", exp.ApproxDistinct), ("approx_percentile", exp.ApproxQuantile)):
        if tree.find(cls):
            findings.append(_finding("approx", name=name))
    if tree.find(exp.AtTimeZone) or any(dt.is_type(exp.DataType.Type.TIMESTAMPTZ) for dt in tree.find_all(exp.DataType)):
        findings.append(_finding("timezone"))
    if tree.find(exp.DateDiff):
        flags.add("datediff")
    if tree.find(exp.TableSample):
        findings.append(_finding("tablesample"))
    for st in tree.find_all(exp.StrToTime, exp.TimeToStr):
        fmt = st.args.get("format")
        if isinstance(fmt, exp.Literal) and fmt.is_string:
            before = fmt.this
            try:
                after_node = st.copy()
                after = re.search(r"'([^']*)'\)?\s*$", after_node.sql(WRITE))
                after = after.group(1) if after else "?"
            except Exception:  # pragma: no cover
                after = "?"
            if before != after:
                findings.append(_finding("datetime_pattern", before=before, after=after))


class _Flags(set):
    pass


def _ordered_nulls_changed(src_sql, out_sql):
    return bool(re.search(r"\bNULLS\s+(LAST|FIRST)\b", out_sql, re.I)) and not re.search(r"\bNULLS\s+(LAST|FIRST)\b", src_sql, re.I)


def _unknown_functions(spark_sql):
    names = []
    try:
        tree = sqlglot.parse_one(spark_sql, read=WRITE)
    except Exception:
        return names
    for fn in tree.find_all(exp.Anonymous):
        n = fn.name.lower()
        if n not in SPARK_BUILTINS and n not in names:
            names.append(n)
    return names


# ---------------------------------------------------------------- one statement

def convert_statement(text, index):
    findings = []
    flags = _Flags()
    try:
        tree = sqlglot.parse_one(text, read=READ)
    except (ParseError, TokenError) as e:
        detail = str(e).split("\n")[0][:200]
        return {"name": f"query_{index}", "kind": "error", "source": text, "spark_sql": "", "select_sql": "",
                "deps": [], "findings": [_finding("parse_error", detail=detail)], "error": detail}

    kind = "query"
    name = f"query_{index}"
    body = tree
    if isinstance(tree, exp.Create) and (tree.args.get("kind") or "").upper() in ("VIEW", "TABLE"):
        target = tree.this
        tbl = target.this if isinstance(target, exp.Schema) else target
        if isinstance(tbl, exp.Table):
            cat = tbl.args.get("catalog")
            if cat is not None and cat.name.lower() == "awsdatacatalog":
                tbl.set("catalog", None)
            name = ".".join(p.name for p in (tbl.args.get("db"), tbl.this) if p is not None)
        kind = "view" if tree.args["kind"].upper() == "VIEW" else "table"
        body = tree.expression
        if kind == "table" and tree.args.get("properties") is not None:
            findings.append(_finding("ctas"))
            tree.set("properties", None)
        if body is None:
            return {"name": name, "kind": "error", "source": text, "spark_sql": "", "select_sql": "", "deps": [],
                    "findings": [_finding("parse_error", detail="CREATE without AS SELECT")], "error": "CREATE without AS SELECT"}
    else:
        findings.append(_finding("not_a_view", name=name))

    _rewrite(tree, findings, flags)

    try:
        spark_sql = tree.sql(WRITE, pretty=True)
        select_sql = body.sql(WRITE, pretty=True)
    except Exception as e:  # pragma: no cover - generator failures are rare
        detail = str(e)[:200]
        return {"name": name, "kind": "error", "source": text, "spark_sql": "", "select_sql": "", "deps": [],
                "findings": [_finding("parse_error", detail=detail)], "error": detail}

    if "array_index" in flags:
        findings.append(_finding("array_index"))
    if "map_subscript" in flags:
        findings.append(_finding("map_subscript"))
    if "regexp_group" in flags:
        findings.append(_finding("regexp_group"))
    if "datediff" in flags:
        findings.append(_finding("datediff_version"))
    if "cast" in flags:
        findings.append(_finding("cast_semantics"))
    if _ordered_nulls_changed(text, select_sql):
        findings.append(_finding("nulls_order"))
    for n in _unknown_functions(select_sql):
        hint = UNKNOWN_HINTS.get(n)
        hint_en = f"Suggested: {hint}." if hint else "Register a UDF with the same name or rewrite the expression."
        f = _finding("unknown_function", name=n, hint=hint_en)
        f["pt"] = T["unknown_function"][2].format(
            name=n, hint=(f"Sugestão: {hint}." if hint else "Registre uma UDF com o mesmo nome ou reescreva a expressão."))
        findings.append(f)

    # tables this statement reads, without its own CTE names
    ctes = {c.alias_or_name.lower() for c in body.find_all(exp.CTE)}
    deps = []
    for t in body.find_all(exp.Table):
        tn = ".".join(p.name for p in (t.args.get("db"), t.this) if p is not None)
        if tn and tn.lower() not in ctes and tn not in deps:
            deps.append(tn)

    return {"name": name, "kind": kind, "source": text, "spark_sql": spark_sql, "select_sql": select_sql,
            "deps": deps, "findings": findings, "error": None}


# ---------------------------------------------------------------- batch

def _order(items, findings):
    names = {it["name"].lower(): it for it in items if it["kind"] != "error"}

    def local_deps(it):
        out = []
        for d in it["deps"]:
            key = d.lower()
            if key in names and key != it["name"].lower():
                out.append(key)
            elif "." in key and key.split(".", 1)[1] in names and "." not in key.split(".", 1)[1]:
                out.append(key.split(".", 1)[1])
            elif "." not in key:
                match = [n for n in names if n.split(".")[-1] == key]
                if len(match) == 1 and match[0] != it["name"].lower():
                    out.append(match[0])
        return out

    graph = {n: local_deps(it) for n, it in names.items()}
    order, state = [], {}
    cycle_nodes = []

    def visit(n, stack):
        if state.get(n) == 2:
            return
        if state.get(n) == 1:
            cyc = stack[stack.index(n):] + [n]
            cycle_nodes.append(cyc)
            return
        state[n] = 1
        for d in graph.get(n, []):
            visit(d, stack + [n])
        state[n] = 2
        order.append(n)

    for n in names:  # keep the user's order where there are no dependencies
        visit(n, [])
    if cycle_nodes:
        findings.append(_finding("cycle", names=" → ".join(names[c]["name"] for c in cycle_nodes[0])))
    return [names[n]["name"] for n in order], {names[n]["name"]: [names[d]["name"] for d in graph[n]] for n in names}


def _py_str(sql):
    s = sql.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    return '"""\n' + s + '\n"""'


def _temp_name(name):
    return re.sub(r"[^0-9A-Za-z_]", "_", name.replace(".", "__"))


def build_job(items, order, local_deps, opts):
    mode = opts.get("mode", "materialize")
    target_db = (opts.get("target_db") or "").strip()
    s3 = (opts.get("s3_path") or "").strip().rstrip("/")
    fmt = opts.get("format", "parquet")
    by_name = {it["name"]: it for it in items}
    lines = [
        "# AWS Glue PySpark job generated by SparkPort (https://telpe.ai/sparkport/)",
        f"# Engine {ENGINE_VERSION} - from Athena / Presto SQL to Spark SQL. Target: AWS Glue 4.0+ (Spark 3.3+).",
        "# Review the migration report before running in production.",
        "import sys",
        "",
        "from awsglue.context import GlueContext",
        "from awsglue.job import Job",
        "from awsglue.utils import getResolvedOptions",
        "from pyspark.context import SparkContext",
        "",
    ]
    params = ["JOB_NAME"]
    if mode == "materialize":
        params += ["TARGET_DATABASE", "TARGET_PATH"]
    lines += [
        f"args = getResolvedOptions(sys.argv, {params!r})",
        "sc = SparkContext()",
        "glue_context = GlueContext(sc)",
        "spark = glue_context.spark_session",
        "job = Job(glue_context)",
        'job.init(args["JOB_NAME"], args)',
        "",
        "# Athena evaluates timestamps in UTC; keep Spark on the same clock.",
        'spark.conf.set("spark.sql.session.timeZone", "UTC")',
        "",
    ]
    if mode == "materialize":
        lines += [
            '# Job parameters: --TARGET_DATABASE ' + (target_db or "analytics") + ' --TARGET_PATH ' + (s3 or "s3://your-bucket/warehouse"),
            'TARGET_DATABASE = args["TARGET_DATABASE"]',
            'TARGET_PATH = args["TARGET_PATH"].rstrip("/")',
            "",
        ]
    lines += ["# Views in dependency order: each one can read the ones above it."]
    temp_of = {n: _temp_name(n) for n in order}
    lines.append("VIEWS = [")
    for n in order:
        it = by_name[n]
        sql = it["select_sql"]
        # point references to views of this batch at their temp view names
        try:
            tree = sqlglot.parse_one(sql, read=WRITE)
            for t in tree.find_all(exp.Table):
                tn = ".".join(p.name for p in (t.args.get("db"), t.this) if p is not None)
                for dep in local_deps.get(n, []):
                    if tn.lower() == dep.lower() or tn.lower() == dep.split(".")[-1].lower():
                        t.replace(exp.to_table(temp_of[dep]).as_(t.alias_or_name) if t.alias else exp.to_table(temp_of[dep]))
            sql = tree.sql(WRITE, pretty=True)
        except Exception:  # pragma: no cover
            pass
        lines.append(f'    ("{n}", "{temp_of[n]}", {_py_str(sql)}),')
    lines.append("]")
    lines += [
        "",
        "for name, temp_view, sql in VIEWS:",
        "    df = spark.sql(sql)",
        "    df.createOrReplaceTempView(temp_view)",
    ]
    if mode == "materialize":
        lines += [
            '    table = name.split(".")[-1]',
            f'    (df.write.mode("overwrite").format("{fmt}")',
            '        .option("path", f"{TARGET_PATH}/{table}")',
            '        .saveAsTable(f"{TARGET_DATABASE}.{table}"))',
            '    print(f"wrote {TARGET_DATABASE}.{table}")',
        ]
    else:
        lines += ['    print(f"registered temp view {temp_view}")']
    lines += ["", "job.commit()", ""]
    return "\n".join(lines)


def convert(sql_text, options_json="{}"):
    opts = json.loads(options_json or "{}")
    limit = int(opts.get("limit") or 0)
    stmts = split_statements(sql_text or "")
    total = len(stmts)
    truncated = bool(limit and total > limit)
    if truncated:
        stmts = stmts[:limit]
    items = []
    seen = {}
    batch_findings = []
    for i, (line, s) in enumerate(stmts, 1):
        it = convert_statement(s, i)
        it["line"] = line
        key = it["name"].lower()
        if key in seen and it["kind"] != "error":
            batch_findings.append(_finding("dup_view", name=it["name"]))
            items[seen[key]]["kind"] = "error"
            items[seen[key]]["superseded"] = True
        seen[key] = len(items)
        items.append(it)
    live = [it for it in items if it["kind"] != "error"]
    order, deps = _order(live, batch_findings) if live else ([], {})
    job = build_job(live, order, deps, opts) if live else ""
    counts = {"error": 0, "warning": 0, "fixed": 0, "info": 0}
    for it in items:
        if it.get("superseded"):
            continue
        for f in it["findings"]:
            counts[f["level"]] += 1
    for f in batch_findings:
        counts[f["level"]] += 1
    return json.dumps({
        "engine": ENGINE_VERSION,
        "sqlglot": sqlglot.__version__,
        "items": [it for it in items if not it.get("superseded")],
        "order": order,
        "deps": deps,
        "batch_findings": batch_findings,
        "job_py": job,
        "counts": counts,
        "total_statements": total,
        "truncated": truncated,
    })

"""Last look at every converted statement, before it gets a status: would the target accept it?

    1. read it back with the target's own dialect, strictly;
    2. look for constructs and functions the target does not have (engine/functions.json);
    3. where an engine is at hand, prepare it there against empty tables (prepare.py).

Anything that does not pass becomes an "error" finding. Passing means the target accepts the statement,
not that it gives the same answer: that is what the parity checks are for.
"""
from __future__ import annotations

import json
import os
import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ErrorLevel, ParseError, TokenError
from sqlglot.tokens import TokenType

HERE = os.path.dirname(os.path.abspath(__file__))
_LISTS = {}


def functions(dialect):
    """The function names an engine has, or None when there is no list for it."""
    if not _LISTS:
        with open(os.path.join(HERE, "functions.json"), encoding="utf-8") as fh:
            _LISTS.update({d: set(v.split()) for d, v in json.load(fh).items()})
        _LISTS["presto"] = _LISTS["athena"] = _LISTS["trino"]
    return _LISTS.get(dialect)


DIALECTS = {"postgres", "redshift", "snowflake", "bigquery", "duckdb", "clickhouse", "spark", "databricks", "hive", "trino", "presto",
            "athena", "mysql", "sqlite", "tsql", "oracle", "teradata"}
SPARKS = {"spark", "databricks", "hive"}
PRESTOS = {"trino", "presto", "athena"}
DISTINCT_ON = {"postgres", "duckdb", "clickhouse"}
QUALIFY = {"snowflake", "bigquery", "databricks", "duckdb", "teradata", "redshift", "clickhouse"}
_ORDER_IN_AGG = {"postgres", "duckdb", "bigquery"} | PRESTOS
_ARRAYS = {"postgres", "redshift", "snowflake", "bigquery", "duckdb", "clickhouse"} | SPARKS | PRESTOS

# (what it is in English, in Portuguese, does this node use it?, the engines that have it)
CONSTRUCTS = [
    ("CONNECT BY / START WITH (hierarchical query)", "CONNECT BY / START WITH (consulta hierárquica)",
     lambda n: isinstance(n, (exp.Connect, exp.Prior)), {"oracle", "snowflake", "redshift"}),
    ("NOCYCLE in CONNECT BY", "NOCYCLE em CONNECT BY", lambda n: isinstance(n, exp.Connect) and n.args.get("nocycle"), {"oracle", "redshift"}),
    ("the ROWNUM pseudo-column", "a pseudocoluna ROWNUM", lambda n: _bare(n, "ROWNUM"), {"oracle"}),
    ("SYSDATE without parentheses", "SYSDATE sem parênteses", lambda n: _bare(n, "SYSDATE"), {"oracle", "redshift"}),
    ("the pseudo-column _TABLE_SUFFIX / _PARTITIONTIME", "a pseudocoluna _TABLE_SUFFIX / _PARTITIONTIME",
     lambda n: _bare(n, "_TABLE_SUFFIX", "_PARTITIONTIME", "_PARTITIONDATE"), {"bigquery"}),
    ("a wildcard table (name_*)", "tabela curinga (nome_*)",
     lambda n: isinstance(n, exp.Table) and n.name.endswith("*"), {"bigquery"}),
    ("the (+) outer join mark", "a marca de outer join (+)", lambda n: isinstance(n, exp.Column) and n.args.get("join_mark"),
     {"oracle", "redshift", "snowflake"}),
    ("(FORMAT '...') after a value", "(FORMAT '...') depois de um valor", lambda n: isinstance(n, exp.FormatPhrase), {"teradata"}),
    ("SAMPLE at the end of the query", "SAMPLE no fim da consulta",
     lambda n: isinstance(n, exp.Select) and n.args.get("sample") is not None, {"teradata", "duckdb"}),
    ("LATERAL FLATTEN with named arguments", "LATERAL FLATTEN com argumentos nomeados",
     lambda n: isinstance(n, exp.Lateral) and isinstance(n.this, exp.Explode) and isinstance(n.this.this, exp.Kwarg), {"snowflake"}),
    ("LATERAL VIEW", "LATERAL VIEW", lambda n: isinstance(n, exp.Lateral) and n.args.get("view"), SPARKS),
    ("INSERT ... PARTITION (...)", "INSERT ... PARTITION (...)", lambda n: isinstance(n, exp.Insert) and n.args.get("partition") is not None, SPARKS),
    ("DISTINCT ON", "DISTINCT ON", lambda n: isinstance(n, exp.Distinct) and n.args.get("on") is not None, DISTINCT_ON),
    ("QUALIFY", "QUALIFY", lambda n: isinstance(n, exp.Qualify), QUALIFY),
    ("ILIKE", "ILIKE", lambda n: isinstance(n, exp.ILike),
     {"postgres", "redshift", "snowflake", "duckdb", "databricks", "spark", "clickhouse"}),
    ("PIVOT / UNPIVOT", "PIVOT / UNPIVOT", lambda n: isinstance(n, exp.Pivot),
     {"snowflake", "bigquery", "databricks", "spark", "tsql", "oracle", "duckdb", "redshift"}),
    ("MATCH_RECOGNIZE", "MATCH_RECOGNIZE", lambda n: isinstance(n, exp.MatchRecognize), {"snowflake", "oracle", "databricks"} | PRESTOS),
    ("LIMIT inside an aggregate function", "LIMIT dentro de uma função de agregação",
     lambda n: isinstance(n, exp.AggFunc) and isinstance(n.this, exp.Limit), {"bigquery"}),
    ("ORDER BY inside ARRAY_AGG(...)", "ORDER BY dentro de ARRAY_AGG(...)",
     lambda n: isinstance(n, exp.ArrayAgg) and n.find(exp.Order) is not None, _ORDER_IN_AGG),
    ("LISTAGG without WITHIN GROUP (ORDER BY ...)", "LISTAGG sem WITHIN GROUP (ORDER BY ...)",
     lambda n: isinstance(n, exp.GroupConcat) and not isinstance(n.parent, exp.WithinGroup), DIALECTS - PRESTOS),
    ("WITHIN GROUP (ORDER BY ...)", "WITHIN GROUP (ORDER BY ...)", lambda n: isinstance(n, exp.WithinGroup),
     DIALECTS - {"mysql", "sqlite", "clickhouse", "hive", "bigquery"}),
    ("arrays", "arrays", lambda n: isinstance(n, (exp.Array, exp.Unnest)) or (isinstance(n, exp.Bracket) and n.expressions), _ARRAYS),
]
OPERATORS = {"@>": {"postgres", "duckdb"}, "<@": {"postgres", "duckdb"}, "~*": {"postgres", "redshift"},
             "#>": {"postgres"}, "#>>": {"postgres"}, "?|": {"postgres"}, "?&": {"postgres"}}
# text + number (or text + text): these engines refuse it; the others read the text as a number
NO_TEXT_PLUS = {"bigquery", "clickhouse", "trino", "presto", "athena"}
# engines that take a column outside GROUP BY without an aggregate
LOOSE_GROUP_BY = {"mysql", "sqlite"}

# words that can stand before "(" without being a function
_WORDS = set("""in values as over and or on using not where select from join when then else by with filter group within order
partition union all except intersect limit offset top having qualify lateral distinct between like ilike rlike set sets rollup cube recursive
interval returning is case end materialized separator tablesample bernoulli system reservoir sample ignore respect columns path pivot unpivot for
into table view exists any some key index primary unique references check default both leading trailing fetch first next only outer apply
cross inner left right full natural if div mod xor collate escape at zone start connect prior nocycle""".split())
_TYPES = set("""decimal numeric number varchar varchar2 nvarchar nvarchar2 char nchar bigdecimal bignumeric datetime2 datetimeoffset varbinary binary
string timestamp time date datetime float array map struct row nullable lowcardinality fixedstring datetime64 tuple dec character varying bit raw
nested int integer bigint smallint tinyint signed unsigned real double boolean timestamp_ntz timestamp_ltz timestamp_tz timestamptz""".split())


def _bare(n, *names):
    return isinstance(n, exp.Column) and not n.table and n.name.upper() in names and not n.this.args.get("quoted")


def called(sql, dialect, tree=None):
    """Names used as functions in a statement, in the order they appear."""
    toks = Dialect.get_or_raise(dialect).tokenize(sql)
    skip = {x.alias_or_name.lower() for x in tree.find_all(exp.CTE)} if tree is not None else set()
    out = []
    for i, t in enumerate(toks[:-1]):
        name = t.text.lower()
        if toks[i + 1].token_type != TokenType.L_PAREN or t.token_type in (TokenType.IDENTIFIER, TokenType.STRING):
            continue
        if not re.fullmatch(r"[a-z_]\w*", name) or name in _WORDS - {"left", "right", "if", "mod"} or name in _TYPES or name in skip:
            continue
        prev = toks[i - 1] if i else None
        if prev is not None:
            if prev.token_type in (TokenType.DOT, TokenType.DCOLON, TokenType.ALIAS, TokenType.INTO, TokenType.TABLE, TokenType.R_PAREN,
                                   TokenType.IDENTIFIER):
                continue  # schema.function, a type, or an alias with its columns
            if prev.token_type == TokenType.VAR and prev.text.lower() not in _WORDS:
                continue  # FROM x alias(columns)
        if name not in out:
            out.append(name)
    return out


def _grouped(e):
    """The columns of ROLLUP (a, b), CUBE and GROUPING SETS ((a, b), (a)) are grouped too."""
    return [x for y in e.iter_expressions() for x in _grouped(y)] if isinstance(e, (exp.Rollup, exp.Cube, exp.GroupingSets, exp.Tuple, exp.Paren)) else [e]


def ungrouped(tree):
    """Columns selected next to a GROUP BY without being in it or inside an aggregate (__name__ is a placeholder)."""
    out = []
    for sel in tree.find_all(exp.Select):
        g = sel.args.get("group")
        if g is None or not g.expressions or any(g.args.get(k) for k in ("grouping_sets", "cube", "rollup", "all", "totals")):
            continue
        keys = []
        for e in [x for y in g.expressions for x in _grouped(y)]:
            if isinstance(e, exp.Literal) and not e.is_string and int(e.this) <= len(sel.expressions):
                e = sel.expressions[int(e.this) - 1].unalias()
            elif isinstance(e, exp.Column) and not e.table:
                e = next((p.unalias() for p in sel.expressions if isinstance(p, exp.Alias) and p.alias.lower() == e.name.lower()), e)
            keys.append(e)
        names = {k.name.lower() for k in keys if isinstance(k, exp.Column)}

        def walk(n):
            if n in keys or isinstance(n, (exp.AggFunc, exp.AnonymousAggFunc, exp.Subquery, exp.Select)):
                return
            if isinstance(n, exp.Column):
                if n.name.lower() not in names and not n.name.startswith("__") and not isinstance(n.this, exp.Star):
                    out.append(n)
                return
            for child in n.iter_expressions():
                walk(child)
        for p in sel.expressions:
            walk(p)
    return out


def problems(sql, src, dst, source_sql=""):
    """[(finding code, its values)] for one converted statement; empty when the target should take it."""
    try:
        tree = sqlglot.parse_one(sql, read=dst, error_level=ErrorLevel.RAISE)
    except (ParseError, TokenError) as e:
        return [("invalid_syntax", {"detail": re.sub(r"\x1b\[\d+m", "", str(e)).split("\n")[0][:200]})]
    if isinstance(tree, exp.Command):
        return [("invalid_syntax", {"detail": sql[:80]})]
    out = []

    def missing(what, what_pt):
        if ("missing_construct", {"what": what, "what_pt": what_pt}) not in out:
            out.append(("missing_construct", {"what": what, "what_pt": what_pt}))

    for n in tree.walk():
        for en, pt, uses, has in CONSTRUCTS:
            if dst not in has and uses(n):
                missing(en, pt)
        if src == "teradata" and dst != "teradata" and _bare(n, "DATE", "TIME", "USER"):
            missing(f"{n.name.upper()} on its own", f"{n.name.upper()} sozinho")
        if isinstance(n, (exp.Or, exp.And)) and dst not in ("mysql", "sqlite") and any(isinstance(x, exp.Literal) for x in (n.this, n.expression)):
            missing("a text or number as a condition (in MySQL || means OR)", "um texto ou número como condição (no MySQL, || quer dizer OU)")
        if isinstance(n, exp.Add) and dst != "tsql":
            text = [x.this for x in (n.this, n.expression) if isinstance(x, exp.Literal) and x.is_string]
            if any(dst in NO_TEXT_PLUS or (dst not in ("mysql", "sqlite") and not re.fullmatch(r"\s*[-+]?[\d.]+\s*", t)) for t in text) \
                    and not n.find(exp.Interval):
                missing("+ on text", "+ em texto")
    if src == "sqlite" and dst != "sqlite" and re.search(r"\b(DATE|TIME|DATETIME|JULIANDAY)\s*\([^()]*,\s*'", sql, re.I):
        missing("SQLite's date(value, '+7 days') modifiers", "os modificadores de data do SQLite, date(valor, '+7 days')")
    if isinstance(tree, exp.Create) and tree.expression is None:
        return out  # a table definition: no functions to look up beyond this point
    for t in Dialect.get_or_raise(dst).tokenize(sql):
        if t.text in OPERATORS and dst not in OPERATORS[t.text] and t.token_type != TokenType.STRING:
            missing(f"the operator {t.text}", f"o operador {t.text}")
    if src in LOOSE_GROUP_BY | {"postgres"} and dst not in LOOSE_GROUP_BY:
        cols = ungrouped(tree)
        if cols:
            out.append(("group_by_missing", {"cols": ", ".join(list(dict.fromkeys(c.sql(dst) for c in cols))[:5])}))
    have = functions(dst)
    if have is not None:
        known = functions(src)
        for name in called(sql, dst, tree):
            if name in have:
                continue
            mine = re.search(r"\b" + re.escape(name) + r"\s*\(", source_sql, re.I)
            builtin = name in known if known is not None else any(name in v for v in _LISTS.values())
            if mine and not builtin:
                continue  # the user's own function: reported as a warning, it has to be created there
            out.append(("missing_function", {"name": name.upper()}))
    return out

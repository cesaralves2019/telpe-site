"""Prepare a converted statement on a real engine, against empty tables made up from the statement itself.

SQLite and DuckDB are used when Python has them. Others only when SHIFTPROOF_CHECK names them, as the CI does:
    SHIFTPROOF_CHECK="postgres=postgres://user:pw@localhost/db spark=spark://local"
The empty tables go into a schema of their own, dropped (or rolled back) at the end; a table that already exists is never touched.

Column types are guessed from how each column is used, so a type complaint proves nothing and is ignored.
Only refusals that cannot come from a wrong guess count: syntax, a function that does not exist, GROUP BY.
"""
from __future__ import annotations

import os
import re

import sqlglot
from sqlglot import exp

ON = {"databricks": "spark", "pyspark": "spark"}  # open-source Spark stands in for Databricks
_CONN = {}
OWN = f"shiftproof_check_{os.getpid()}"


def _engines():
    return dict(p.split("=", 1) for p in os.environ.get("SHIFTPROOF_CHECK", "").split() if "=" in p)


def _connect(engine):
    if engine == "sqlite":
        import sqlite3
        return sqlite3.connect(":memory:")
    if engine == "duckdb":
        import duckdb
        return duckdb.connect()
    if engine not in _CONN:
        import verify
        _CONN[engine] = verify.connect(_engines()[engine], write=True)
    return _CONN[engine]


def available(dst):
    """The engine that can prepare statements for this target here, or None."""
    engine = ON.get(dst, dst)
    if engine in _engines():
        return engine
    if engine in ("sqlite", "duckdb"):
        try:
            __import__("sqlite3" if engine == "sqlite" else "duckdb")
            return engine
        except ImportError:
            pass
    return None


_TEXT_USES = (exp.Upper, exp.Lower, exp.Trim, exp.Substring, exp.DPipe, exp.Concat, exp.ConcatWs, exp.Like, exp.ILike, exp.RegexpLike,
              exp.RegexpILike, exp.RegexpExtract, exp.RegexpReplace, exp.Length, exp.StrPosition, exp.StrToDate, exp.StrToTime,
              exp.Initcap, exp.Left, exp.Right, exp.Split, exp.JSONExtract, exp.JSONExtractScalar, exp.GroupConcat)
_DATE_USES = (exp.Extract, exp.DateTrunc, exp.TimestampTrunc, exp.DateAdd, exp.DateSub, exp.DateDiff, exp.TimeToStr, exp.Year, exp.Month,
              exp.Day, exp.TsOrDsAdd, exp.TsOrDsDiff, exp.TsOrDsToDate, exp.Interval)
_NUMBER_USES = (exp.Sum, exp.Avg, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Round, exp.Abs)


def _type(col):
    """BIGINT, TEXT, TIMESTAMP or ARRAY<TEXT>, from the first use that says something."""
    node, child = col.parent, col
    while node is not None and not isinstance(node, (exp.Select, exp.Join)):
        if isinstance(node, (exp.Bracket, exp.Unnest, exp.Explode, exp.ArrayContains, exp.ArrayContainsAll, exp.ArraySize)) and node.this is child:
            return "ARRAY<TEXT>"
        if isinstance(node, _DATE_USES) or isinstance(node, (exp.Add, exp.Sub)) and node.find(exp.Interval):
            return "TIMESTAMP"
        if isinstance(node, _TEXT_USES):
            return "TEXT"
        if isinstance(node, _NUMBER_USES):
            return "BIGINT"
        if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Between, exp.Coalesce, exp.Nullif, exp.If)):
            other = [x for x in node.iter_expressions() if x is not child]
            if any(isinstance(x, exp.Literal) and x.is_string for x in other):
                text = next(x.this for x in other if isinstance(x, exp.Literal) and x.is_string)
                return "TIMESTAMP" if re.match(r"\d{4}-\d\d-\d\d", text) else "TEXT"
            if any(isinstance(x, (exp.CurrentDate, exp.CurrentTimestamp)) or isinstance(x, exp.Cast) and x.to.is_type("date", "timestamp") for x in other):
                return "TIMESTAMP"
            if any(isinstance(x, exp.Literal) for x in other):
                return "BIGINT"
        node, child = node.parent, node
    return "BIGINT" if re.search(r"(^|_)(id|n|qty|cents|amount|count|num|total|price)$", col.name, re.I) else "TEXT"


def tables(tree):
    """{table name as written: {column: type}} for the real tables a statement reads."""
    ctes = {x.alias_or_name.lower() for x in tree.find_all(exp.CTE)}
    out = {}
    for sel in tree.find_all(exp.Select):
        here = {}
        sources = [(sel.args.get("from_") or sel.args.get("from"))] + list(sel.args.get("joins") or [])
        for s in sources:
            t = s.this if s is not None else None
            if isinstance(t, exp.Table) and isinstance(t.this, exp.Identifier) and (t.args.get("db") or t.name.lower() not in ctes):
                key = tuple(p.name for p in (t.args.get("catalog"), t.args.get("db"), t.this) if p is not None)
                here[t.alias_or_name.lower()] = out.setdefault(key, {})
        names = {p.alias.lower() for p in sel.expressions if isinstance(p, exp.Alias)}
        for col in sel.find_all(exp.Column):
            if isinstance(col.this, exp.Star) or col.find_ancestor(exp.Select) is not sel:
                continue
            cols = here.get(col.table.lower()) if col.table else (next(iter(here.values())) if len(here) == 1 or here and len(sources) == 1 else None)
            if cols is not None and (col.table or col.name.lower() not in names or col.find_ancestor(exp.Alias) or col.find_ancestor(exp.Where)):
                if col.name.lower() not in {c.lower() for c in cols}:
                    cols[col.name] = _type(col)
    return out


def _refused(engine, e, sql, dst):
    """The engine's words when the refusal is real; None when a guessed type or name can explain it."""
    msg = str(e).strip()
    first = msg.split("\n")[0][:200]
    if engine == "sqlite":
        real = re.search(r"syntax error|no such function|unrecognized token|wrong number of arguments|misuse of", msg)
    elif engine == "duckdb":
        real = type(e).__name__ == "ParserException" or re.search(r"Function with name .* does not exist|must appear in the GROUP BY", msg)
    elif engine == "postgres":
        code = getattr(e, "sqlstate", None) or ""
        real = code in ("42601", "42803", "42P20", "0A000", "42P19")
        if code == "42883" and (m := re.match(r"function ([\w.]+)\(", msg)):  # right name with a guessed type is not proof
            import check
            real = m.group(1).lower() not in check.functions("postgres")
        if code == "42704":
            real = msg.startswith("type ")
    elif engine == "spark":
        code = e.getCondition() if hasattr(e, "getCondition") else ""
        real = re.match(r"PARSE_|UNRESOLVED_ROUTINE|MISSING_AGGREGATION|MISSING_GROUP_BY|UNSUPPORTED_|WRONG_NUM_ARGS|INVALID_SQL_SYNTAX", code or "")
        if dst == "databricks" and (code == "UNRESOLVED_ROUTINE" or re.search(r"\bQUALIFY\b", sql, re.I)):
            real = False  # Databricks has these and open-source Spark does not
    elif engine == "mysql":
        real = e.args and e.args[0] in (1064, 1305, 1140)
    elif engine == "trino":
        real = getattr(e, "error_name", "") in ("SYNTAX_ERROR", "EXPRESSION_NOT_AGGREGATE", "NOT_SUPPORTED") or "not registered" in msg
    else:
        real = False
    return first if real else None


def prepare(sql, dst):
    """(engine, state, detail): state is "passed", "refused" or "unsure"; None when there is no engine or nothing to prepare."""
    engine = available(dst)
    if engine is None or re.search(r"__\w+__", sql):  # __name__: a Jinja tag, f-string or host variable goes there
        return None
    try:
        tree = sqlglot.parse_one(sql, read=dst)
    except Exception:
        return None
    if not isinstance(tree, exp.Query):
        return None
    made = tables(tree)
    if any(len(k) > 2 for k in made):
        return engine, "unsure", ""
    conn = _connect(engine)
    q = (lambda s: "`" + s + "`") if engine in ("spark", "mysql") else (lambda s: '"' + s + '"')
    run = conn.s.sql if engine == "spark" else conn.cursor().execute
    drops = []
    try:
        try:
            if engine == "postgres":
                run("CREATE SCHEMA shiftproof_check")
                run("SET LOCAL search_path TO shiftproof_check, pg_catalog")
            elif engine in ("mysql", "trino", "spark"):  # a schema of its own: the server can hold real tables with these names
                before = conn.s.catalog.currentDatabase() if engine == "spark" else None
                run(f"CREATE SCHEMA IF NOT EXISTS {OWN}")
                drops += [f"DROP SCHEMA {OWN}"] + ([f"USE {before}"] if before else [])
                run(f"USE {OWN}")
            for db in sorted({k[0] for k in made if len(k) == 2}):
                if engine == "sqlite":
                    run(f"ATTACH ':memory:' AS {q(db)}")
                elif engine in ("postgres", "duckdb"):
                    run(f"CREATE SCHEMA IF NOT EXISTS {q(db.lower() if engine == 'postgres' else db)}")
                else:
                    try:
                        run(f"CREATE SCHEMA {q(db)}")
                        drops.append(f"DROP SCHEMA {q(db)}")
                    except Exception:
                        pass  # it exists, and it is not ours to drop
            for key, cols in made.items():
                fix = str.lower if engine == "postgres" else str
                name = ".".join(q(fix(p)) for p in key)
                body = ", ".join(f"{q(fix(c))} {exp.DataType.build(t).sql(engine)}" for c, t in (cols or {"id": "BIGINT"}).items())
                run(f"CREATE TABLE {name} ({body})" + (" USING parquet" if engine == "spark" else ""))
                drops.append(f"DROP TABLE {name}")  # only what was created here is dropped
        except Exception:
            return engine, "unsure", ""
        try:
            run(sql if engine == "spark" else "EXPLAIN " + sql)
        except Exception as e:
            why = _refused(engine, e, sql, dst)
            return engine, ("refused" if why else "unsure"), why or str(e).split("\n")[0][:200]
        return engine, "passed", ""
    finally:
        if engine == "postgres":
            conn.rollback()
        for d in reversed(drops) if engine in ("mysql", "trino", "spark") else []:
            try:
                run(d)
            except Exception:
                pass
        if engine in ("sqlite", "duckdb"):
            conn.close()

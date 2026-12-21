"""Spark SQL -> PySpark DataFrame API.

Shiftproof converts any source to Spark SQL first (with all its checks), then this module writes the same
query as DataFrame code: spark.table / join / where / groupBy / agg / select / orderBy / limit / union.

The rule is the same as everywhere in Shiftproof: never half-translate. An expression without a plain
DataFrame equivalent is kept as F.expr("<Spark SQL>"), which Spark runs exactly as the SQL would. A query
shape the DataFrame API cannot say safely (correlated subqueries, LATERAL VIEW, GROUPING SETS, ...) is kept
whole as spark.sql(...), and the reason is reported.
"""
import re

import sqlglot
from sqlglot import exp

D = "spark"


class Fallback(Exception):
    """The query is kept as spark.sql(...); the message says why."""


def _q(s):
    return repr(s)


def _ident(name):
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or "") else "`" + (name or "").replace("`", "``") + "`"


def _sql(node):
    return node.sql(D)


def _auto_name(node):
    """The name Spark gives an expression without an alias: the SQL text with lower-case functions
    (COUNT(*) is count(1)). Close to Spark's own naming for the common cases; an alias in the SQL is safer."""
    t = node.sql(D, normalize_functions="lower")
    return re.sub(r"\bcount\(\*\)", "count(1)", t)


# sqlglot expression class -> pyspark.sql.functions name, for calls whose arguments map one to one
FUNCS = {
    exp.Upper: "upper", exp.Lower: "lower", exp.Length: "length", exp.Abs: "abs", exp.Floor: "floor", exp.Ceil: "ceil",
    exp.Sqrt: "sqrt", exp.Ln: "log", exp.Exp: "exp", exp.Year: "year", exp.Month: "month", exp.Day: "dayofmonth",
    exp.Quarter: "quarter", exp.Initcap: "initcap", exp.Reverse: "reverse",
    exp.Sum: "sum", exp.Avg: "avg", exp.Min: "min", exp.Max: "max",
    exp.Stddev: "stddev", exp.StddevSamp: "stddev_samp", exp.StddevPop: "stddev_pop", exp.Variance: "var_samp",
    exp.VariancePop: "var_pop", exp.ArrayAgg: "collect_list",
}
NOARG = {exp.CurrentDate: "current_date", exp.CurrentTimestamp: "current_timestamp"}
WINDOW_FUNCS = {exp.RowNumber: "row_number", "rank": "rank", "dense_rank": "dense_rank", "percent_rank": "percent_rank",
                "cume_dist": "cume_dist"}
BINOPS = {exp.Add: "+", exp.Sub: "-", exp.Mul: "*", exp.Div: "/", exp.Mod: "%", exp.EQ: "==", exp.NEQ: "!=",
          exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.And: "&", exp.Or: "|"}
JOIN_HOW = {"": "inner", "INNER": "inner", "LEFT": "left", "RIGHT": "right", "FULL": "full"}


class Translator:
    def __init__(self, names, prefix):
        self.names = names          # table name (lower, full or last part) -> python variable already built
        self.prefix = prefix        # for CTE variables
        self.pre = []               # lines emitted before the main expression (CTEs)
        self.exprs = 0              # sub-expressions kept as F.expr
        self.windows = False
        self.keys = 0

    # ------------------------------------------------------------ expressions
    def col(self, e):
        if isinstance(e, exp.Paren):
            return self.col(e.this)
        if isinstance(e, exp.Column):
            if isinstance(e.this, exp.Star):
                return f"F.col({_q(e.table + '.*')})" if e.table else 'F.col("*")'
            if e.args.get("db") or e.args.get("catalog"):
                return self.fx(e)
            name = _ident(e.name)
            return f"F.col({_q((_ident(e.table) + '.' if e.table else '') + name)})"
        if isinstance(e, exp.Literal):
            if e.is_string:
                return f"F.lit({_q(e.this)})"
            v = e.this
            return f"F.lit({v})" if re.fullmatch(r"-?\d+", v) and len(v) < 10 else self.fx(e)
        if isinstance(e, exp.Boolean):
            return f"F.lit({'True' if e.this else 'False'})"
        if isinstance(e, exp.Null):
            return "F.lit(None)"
        if isinstance(e, exp.Neg) and isinstance(e.this, exp.Literal) and not e.this.is_string:
            return self.col(exp.Literal.number("-" + e.this.this))
        for cls, op in BINOPS.items():
            if type(e) is cls:
                if cls is exp.Div and e.args.get("typed"):
                    return self.fx(e)
                return f"({self.col(e.this)} {op} {self.col(e.expression)})"
        if isinstance(e, exp.Not):
            inner = e.this.this if isinstance(e.this, exp.Paren) else e.this
            if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
                return f"{self.col(inner.this)}.isNotNull()"
            return f"(~{self.col(e.this)})"
        if isinstance(e, exp.Is) and isinstance(e.expression, exp.Null):
            return f"{self.col(e.this)}.isNull()"
        if isinstance(e, exp.In) and e.args.get("expressions") and not e.args.get("query"):
            return f"{self.col(e.this)}.isin({', '.join(self.col(x) for x in e.expressions)})"
        if isinstance(e, exp.Between):
            return f"{self.col(e.this)}.between({self.col(e.args['low'])}, {self.col(e.args['high'])})"
        if isinstance(e, (exp.Like, exp.ILike)) and isinstance(e.expression, exp.Literal) and not e.args.get("escape"):
            return f"{self.col(e.this)}.{'like' if isinstance(e, exp.Like) else 'ilike'}({_q(e.expression.this)})"
        if isinstance(e, exp.RegexpLike) and isinstance(e.expression, exp.Literal):
            return f"{self.col(e.this)}.rlike({_q(e.expression.this)})"
        if isinstance(e, exp.Case) and not e.this:
            out = "F"
            for w in e.args.get("ifs") or []:
                out += f".when({self.col(w.this)}, {self.col(w.args['true'])})"
            if e.args.get("default") is not None:
                out += f".otherwise({self.col(e.args['default'])})"
            return out
        if isinstance(e, exp.If) and e.args.get("false") is not None:
            return f"F.when({self.col(e.this)}, {self.col(e.args['true'])}).otherwise({self.col(e.args['false'])})"
        if isinstance(e, exp.Coalesce):
            return f"F.coalesce({', '.join(self.col(x) for x in [e.this] + list(e.expressions))})"
        if isinstance(e, exp.Cast) and not isinstance(e, exp.TryCast):
            return f"{self.col(e.this)}.cast({_q(e.to.sql(D))})"
        if isinstance(e, exp.Count):
            arg = e.this
            if isinstance(arg, exp.Star) or arg is None:
                return 'F.count(F.lit(1))'
            if isinstance(arg, exp.Distinct):
                return f"F.countDistinct({', '.join(self.col(x) for x in arg.expressions)})"
            return f"F.count({self.col(arg)})"
        if type(e) in NOARG:
            return f"F.{NOARG[type(e)]}()"
        fn = FUNCS.get(type(e))
        if fn and len([v for v in e.args.values() if v not in (None, [], False)]) == 1 and isinstance(e.this, exp.Expression) \
                and not isinstance(e.this, exp.Distinct):
            return f"F.{fn}({self.col(e.this)})"
        if isinstance(e, exp.Round) and e.args.get("decimals") is not None and isinstance(e.args["decimals"], exp.Literal):
            return f"F.round({self.col(e.this)}, {e.args['decimals'].this})"
        if isinstance(e, exp.Round) and len([v for v in e.args.values() if v not in (None, [], False)]) == 1:
            return f"F.round({self.col(e.this)})"
        if isinstance(e, exp.Window):
            return self.window(e)
        return self.fx(e)

    def fx(self, e):
        """Kept as Spark SQL: F.expr runs it exactly as the SQL would."""
        if e.find(exp.Subquery, exp.Exists, exp.Select):
            raise Fallback("a subquery inside an expression")
        self.exprs += 1
        return f"F.expr({_q(_sql(e))})"

    def window(self, w):
        if w.args.get("spec") is not None or w.args.get("alias") or w.args.get("over") not in (None, "OVER"):
            return self.fx(w)
        self.windows = True
        f = w.this
        name = WINDOW_FUNCS.get(type(f)) or (WINDOW_FUNCS.get(f.name.lower()) if isinstance(f, exp.Anonymous) and not f.expressions else None)
        call = f"F.{name}()" if name else self.col(f)
        spec = "Window"
        part = w.args.get("partition_by") or []
        if part:
            spec += f".partitionBy({', '.join(self.col(x) for x in part)})"
        order = w.args.get("order")
        if order:
            spec += f".orderBy({', '.join(self.order(o) for o in order.expressions)})"
        if spec == "Window":
            spec = "Window.partitionBy()"
        return f"{call}.over({spec})"

    def order(self, o, sub=None):
        e = o.this if isinstance(o, exp.Ordered) else o
        c = sub(e) if sub else self.col(e)
        desc = bool(o.args.get("desc")) if isinstance(o, exp.Ordered) else False
        nf = o.args.get("nulls_first") if isinstance(o, exp.Ordered) else None
        # Spark: ASC puts NULLs first, DESC puts them last; say it only when it differs
        if desc:
            return f"{c}.desc_nulls_first()" if nf else f"{c}.desc()"
        return f"{c}.asc_nulls_last()" if nf is False else f"{c}.asc()"

    # ------------------------------------------------------------ relations
    def table(self, t):
        if not isinstance(t, exp.Table) or t.args.get("joins") or isinstance(t.this, exp.Func):
            raise Fallback("a table function or unusual FROM")
        full = ".".join(p for p in (t.catalog, t.db, t.name) if p)
        alias = t.alias or t.name
        var = self.names.get(full.lower()) or (self.names.get(t.name.lower()) if not t.db else None)
        base = var if var else f"spark.table({_q(full)})"
        return f"{base}.alias({_q(alias)})"

    def relation(self, r):
        if isinstance(r, exp.Table):
            return self.table(r)
        if isinstance(r, exp.Subquery) and isinstance(r.this, (exp.Select, exp.SetOperation)):
            if not r.alias:
                raise Fallback("a subquery without an alias")
            return f"({self.query(r.this)}).alias({_q(r.alias)})"
        raise Fallback("an unusual FROM item")

    def query(self, q):
        if isinstance(q, exp.Subquery):
            return self.query(q.this)
        if isinstance(q, exp.SetOperation):
            return self.setop(q)
        if not isinstance(q, exp.Select):
            raise Fallback("not a SELECT")
        return self.select(q)

    def setop(self, q):
        if q.args.get("with_"):
            self.ctes(q.args["with_"])
        if q.args.get("by_name") or q.args.get("side") or q.args.get("kind") or q.args.get("on"):
            raise Fallback("UNION BY NAME or a set operation with options")
        left, right = self.query(q.this), self.query(q.expression)
        distinct = q.args.get("distinct") is not False
        if isinstance(q, exp.Union):
            out = f"({left}).union({right})" + (".distinct()" if distinct else "")
        elif isinstance(q, exp.Intersect):
            out = f"({left}).{'intersect' if distinct else 'intersectAll'}({right})"
        else:
            out = f"({left}).{'subtract' if distinct else 'exceptAll'}({right})"
        order = q.args.get("order")
        if order:
            names = set()
            for e in q.this.selects if isinstance(q.this, exp.Select) else []:
                names.add(e.alias_or_name.lower())
            parts = []
            for o in order.expressions:
                e = o.this
                if isinstance(e, exp.Column) and not e.table and e.name.lower() in names:
                    parts.append(self.order(o))
                elif isinstance(e, exp.Literal) and not e.is_string:
                    raise Fallback("ORDER BY position after UNION")
                else:
                    raise Fallback("ORDER BY an expression after UNION")
            out += f".orderBy({', '.join(parts)})"
        out = self.limit(q, out)
        return out

    def limit(self, q, out):
        if q.args.get("offset"):
            raise Fallback("OFFSET")
        lim = q.args.get("limit")
        if lim:
            n = lim.expression if isinstance(lim, exp.Limit) else None
            if not (isinstance(n, exp.Literal) and n.this.isdigit()):
                raise Fallback("a LIMIT that is not a number")
            out += f".limit({n.this})"
        return out

    def ctes(self, w):
        if w.args.get("recursive"):
            raise Fallback("a recursive WITH")
        for cte in w.expressions:
            if cte.args.get("alias") and cte.args["alias"].columns:
                raise Fallback("a WITH clause with column names")
            var = self.prefix + "_" + re.sub(r"\W", "_", cte.alias).lower()
            code = self.query(cte.this)
            self.pre.append(f"{var} = {code}")
            self.names[cte.alias.lower()] = var

    def select(self, s):
        for key in ("laterals", "pivots", "qualify", "into", "kind", "sample", "connect", "prewhere", "windows", "cluster",
                    "distribute", "sort", "locks", "match", "settings", "format", "options"):
            if s.args.get(key):
                raise Fallback(f"{key.upper()} in the query")
        if isinstance(s.args.get("distinct"), exp.Distinct) and s.args["distinct"].args.get("on"):
            raise Fallback("DISTINCT ON")
        if s.args.get("with_"):
            self.ctes(s.args["with_"])
        frm = s.args.get("from_")
        if frm is None:
            df = "spark.range(1)"
        else:
            df = self.relation(frm.this)
        for j in s.args.get("joins") or []:
            df = self.join(df, j)
        where = s.args.get("where")
        if where is not None:
            cond, semis = self.where_parts(where.this)
            for kind, left, sub in semis:
                df = self.semi(df, kind, left, sub)
            if cond is not None:
                df += f".where({self.col(cond)})"
        group = s.args.get("group")
        aggs = [e for e in s.expressions if e.find(exp.AggFunc) and not self._only_in_windows(e)]
        having = s.args.get("having")
        if group is not None or aggs or having is not None:
            return self.grouped(s, df, group, having)
        if any(isinstance(e, exp.Star) for e in s.expressions):
            if len(s.expressions) != 1:
                raise Fallback("* next to other columns")
            cols = None
        else:
            cols = [self.named(e) for e in s.expressions]
        distinct = s.args.get("distinct") is not None
        order = s.args.get("order")
        aliases = {e.alias.lower(): e.this for e in s.expressions if isinstance(e, exp.Alias)}
        if order and not distinct:
            def sub(e):
                if isinstance(e, exp.Column) and not e.table and e.name.lower() in aliases:
                    return self.col(aliases[e.name.lower()])
                if isinstance(e, exp.Literal) and not e.is_string and e.this.isdigit():
                    if cols is None:
                        raise Fallback("ORDER BY position with SELECT *")
                    return self.col(s.expressions[int(e.this) - 1].unalias())
                return self.col(e)
            df += f".orderBy({', '.join(self.order(o, sub) for o in order.expressions)})"
        if cols is not None:
            df += f".select({', '.join(cols)})"
        if distinct:
            df += ".distinct()"
            if order:
                outs = {e.alias_or_name.lower() for e in s.expressions}
                parts = []
                for o in order.expressions:
                    e = o.this
                    if isinstance(e, exp.Column) and e.name.lower() in outs:
                        parts.append(self.order(o, lambda x: f"F.col({_q(_ident(x.name))})"))
                    else:
                        raise Fallback("ORDER BY a column that DISTINCT removed")
                df += f".orderBy({', '.join(parts)})"
        return self.limit(s, df)

    def _only_in_windows(self, e):
        return all(a.find_ancestor(exp.Window) for a in e.find_all(exp.AggFunc))

    def named(self, e, sub=None):
        conv = sub or self.col
        if isinstance(e, exp.Alias):
            return f"{conv(e.this)}.alias({_q(e.alias)})"
        if isinstance(e, exp.Column):
            return conv(e)
        # no alias: Spark names the column the same way for the SQL and for the DataFrame expression
        return conv(e)

    def join(self, df, j):
        if j.args.get("method") or j.args.get("global_"):
            raise Fallback("a special join")
        side, kind = (j.args.get("side") or "").upper(), (j.args.get("kind") or "").upper()
        right = self.relation(j.this)
        using = j.args.get("using")
        on = j.args.get("on")
        if kind == "CROSS" or (not on and not using and kind in ("", "INNER") and not side):
            return f"{df}.crossJoin({right})"
        if kind in ("SEMI", "ANTI"):
            how = "left_semi" if kind == "SEMI" else "left_anti"
        elif kind in ("", "INNER", "OUTER") and side in JOIN_HOW:
            how = JOIN_HOW[side]
        else:
            raise Fallback(f"{side} {kind} JOIN".strip())
        if using:
            return f"{df}.join({right}, [{', '.join(_q(u.name) for u in using)}], {_q(how)})"
        if on is None:
            raise Fallback("a join without a condition")
        return f"{df}.join({right}, {self.col(on)}, {_q(how)})"

    def where_parts(self, cond):
        """Top-level AND terms that are `x IN (SELECT ...)` become semi joins; the rest stays a filter."""
        terms = list(cond.flatten()) if isinstance(cond, exp.And) else [cond]
        keep, semis = [], []
        for t in terms:
            if isinstance(t, exp.In) and t.args.get("query") is not None and not isinstance(t.this, exp.Tuple):
                sub = t.args["query"]
                sub = sub.this if isinstance(sub, exp.Subquery) else sub
                if isinstance(sub, exp.Select) and len(sub.expressions) == 1 and not self._correlated(sub):
                    semis.append(("left_semi", t.this, sub))
                    continue
            if t.find(exp.Subquery, exp.Exists) or (isinstance(t, exp.In) and t.args.get("query") is not None):
                raise Fallback("a subquery in WHERE")
            keep.append(t)
        cond = None
        for t in keep:
            cond = t if cond is None else exp.And(this=cond, expression=t)
        return cond, semis

    def _correlated(self, sub):
        inner = {(t.alias_or_name or "").lower() for t in sub.find_all(exp.Table)}
        return any(c.table and c.table.lower() not in inner for c in sub.find_all(exp.Column))

    def semi(self, df, how, left, sub):
        self.keys += 1
        k = f"_semi{self.keys}"
        right = f"({self.query(sub)}).select({self.col(sub.expressions[0].unalias())}.alias({_q(k)}))"
        return f"{df}.join({right}, {self.col(left)} == F.col({_q(k)}), {_q(how)})"

    def grouped(self, s, df, group, having):
        if group is not None and any(group.args.get(k) for k in ("grouping_sets", "cube", "rollup", "totals")):
            raise Fallback("GROUPING SETS, CUBE or ROLLUP")
        if any(isinstance(e, exp.Star) for e in s.expressions):
            raise Fallback("* with GROUP BY")
        if any(e.find(exp.Window) for e in s.expressions):
            raise Fallback("a window function over grouped rows")
        if s.args.get("distinct") is not None:
            raise Fallback("SELECT DISTINCT with GROUP BY")
        aliases = {e.alias.lower(): e.this for e in s.expressions if isinstance(e, exp.Alias)}
        keys = []
        for g in (group.expressions if group is not None else []):
            if isinstance(g, exp.Literal) and not g.is_string and g.this.isdigit():
                g = s.expressions[int(g.this) - 1].unalias()
            elif isinstance(g, exp.Column) and not g.table and g.name.lower() in aliases:
                a = aliases[g.name.lower()]
                if not (isinstance(a, exp.Column) and a.name.lower() == g.name.lower()):
                    # Spark groups by a table column of that name if there is one, else by the alias:
                    # without the table schema that cannot be told apart, so SQL decides.
                    raise Fallback("GROUP BY a name that is also a column alias")
                g = a
            keys.append(g)
        key_sql = [_sql(k) for k in keys]
        agg_nodes, agg_sql = [], []

        def collect(e):
            for a in e.find_all(exp.AggFunc):
                if a.find_ancestor(exp.AggFunc) is not None and a.find_ancestor(exp.AggFunc) is not a:
                    continue
                if isinstance(a.parent, exp.Filter):  # COUNT(*) FILTER (WHERE ...) is one aggregate
                    a = a.parent
                if _sql(a) not in agg_sql:
                    agg_sql.append(_sql(a))
                    agg_nodes.append(a)
        for e in s.expressions:
            collect(e)
        if having is not None:
            collect(having.this)
        order = s.args.get("order")
        if order:
            for o in order.expressions:
                collect(o.this)

        names = {}  # bare column name -> key index, for keys that are plain columns
        for i, k in enumerate(keys):
            if isinstance(k, exp.Column):
                names.setdefault(k.name.lower(), []).append(i)

        def sub(e):
            """An expression over the grouped rows: keys and aggregates become columns of the aggregated frame."""
            e = e.copy()
            def rep(n):
                t = _sql(n)
                if t in agg_sql:
                    return exp.column(f"_agg{agg_sql.index(t)}")
                if t in key_sql:
                    return exp.column(f"_g{key_sql.index(t)}")
                if isinstance(n, exp.Column) and n.name.lower() in names and len(names[n.name.lower()]) == 1:
                    return exp.column(f"_g{names[n.name.lower()][0]}")
                return n
            e = e.transform(rep)
            for c in e.find_all(exp.Column):
                if not re.fullmatch(r"_(g|agg)\d+", c.name):
                    raise Fallback(f"the column {c.sql(D)} is neither grouped nor aggregated")
            return self.col(e)

        gb = ", ".join(f"{self.col(k)}.alias('_g{i}')" for i, k in enumerate(keys))
        ag = ", ".join(f"{self.col(a)}.alias('_agg{i}')" for i, a in enumerate(agg_nodes))
        df += f".groupBy({gb})" + (f".agg({ag})" if ag else ".agg(F.count(F.lit(1)).alias('_n'))" if not keys else ".count()")
        if having is not None:
            df += f".where({sub(having.this)})"
        if order:
            def osub(e):
                if isinstance(e, exp.Column) and not e.table and e.name.lower() in aliases:
                    return sub(aliases[e.name.lower()])
                if isinstance(e, exp.Literal) and not e.is_string and e.this.isdigit():
                    return sub(s.expressions[int(e.this) - 1].unalias())
                return sub(e)
            df += f".orderBy({', '.join(self.order(o, osub) for o in order.expressions)})"
        out = []
        for e in s.expressions:
            if isinstance(e, exp.Alias):
                out.append(f"{sub(e.this)}.alias({_q(e.alias)})")
            elif isinstance(e, exp.Column):
                out.append(f"{sub(e)}.alias({_q(e.name)})")
            else:
                out.append(f"{sub(e)}.alias({_q(_auto_name(e))})")
        df += f".select({', '.join(out)})"
        return self.limit(s, df)


def _fmt(code, indent=4):
    """One chained call per line, so a reviewer reads it like the SQL it came from."""
    out, depth, i, s, cur = [], 0, 0, code, ""
    quote = None
    while i < len(s):
        ch = s[i]
        if quote:
            cur += ch
            if ch == "\\":
                cur += s[i + 1]
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            cur += ch
        elif ch in "([":
            depth += 1
            cur += ch
        elif ch in ")]":
            depth -= 1
            cur += ch
        elif ch == "." and depth == 0 and s[i + 1:i + 2].isalpha() and ")" in cur:
            out.append(cur)
            cur = "."
        else:
            cur += ch
        i += 1
    out.append(cur)
    if len(out) == 1:
        return out[0]
    return "(\n" + "\n".join(" " * indent + p.strip() for p in out) + "\n)"


def to_dataframe(sql, names, prefix):
    """Spark SQL (a SELECT or set operation) -> (pre_lines, expression_code, stats).
    Raises Fallback when the query stays as spark.sql."""
    tree = sqlglot.parse_one(sql, read=D)
    tr = Translator(dict(names), prefix)
    code = tr.query(tree)
    pre = []
    for line in tr.pre:
        var, rhs = line.split(" = ", 1)
        pre.append(f"{var} = {_fmt(rhs)}")
    return pre, _fmt(code), {"exprs": tr.exprs, "windows": tr.windows}

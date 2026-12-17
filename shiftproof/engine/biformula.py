"""Shiftproof BI formulas: Tableau calculations <-> DAX.

Both languages are parsed into one small tree, then written out in the other language. Every
translation carries a level, the same words the SQL side uses:
  auto    same result, nothing to check
  review  translated, but the number can differ in some views: compare before you switch
  manual  no faithful translation: a person rebuilds it (the reason and a suggestion come with it)

Nodes are tuples: ("num", v) ("str", v) ("bool", v) ("null",) ("field", name) ("col", table, col)
("meas", name) ("param", name) ("id", name) ("call", NAME, [args]) ("bin", op, l, r) ("un", op, x)
("if", [(cond, value)], else) ("case", expr, [(when, then)], else) ("lod", kind, [dims], expr)
("var", [(name, expr)], body) ("set", [items]).
"""
from __future__ import annotations

import re


class FormulaError(Exception):
    pass


# ------------------------------------------------------------------ lexers
def _skip_comments(s, i, dax):
    n = len(s)
    while i < n:
        if s[i].isspace():
            i += 1
        elif s.startswith("//", i) or (dax and s.startswith("--", i)):
            j = s.find("\n", i)
            i = n if j < 0 else j + 1
        elif s.startswith("/*", i):
            j = s.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            break
    return i


def _bracket(s, i):
    """[name] with ]] as an escaped ]; returns (name, next index)."""
    j, out = i + 1, []
    while j < len(s):
        if s[j] == "]":
            if s.startswith("]]", j):
                out.append("]")
                j += 2
                continue
            return "".join(out), j + 1
        out.append(s[j])
        j += 1
    raise FormulaError("unclosed [")


def _quoted(s, i, q):
    j, out = i + 1, []
    while j < len(s):
        if s[j] == q:
            if s.startswith(q + q, j):
                out.append(q)
                j += 2
                continue
            return "".join(out), j + 1
        out.append(s[j])
        j += 1
    raise FormulaError("unclosed string")


_NUM = re.compile(r"\d+(\.\d*)?([eE][+-]?\d+)?|\.\d+([eE][+-]?\d+)?")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_HASHDATE = re.compile(r"#([^#]+)#")


def lex_tableau(s):
    toks, i = [], 0
    while True:
        i = _skip_comments(s, i, False)
        if i >= len(s):
            break
        c = s[i]
        if c == "[":
            name, i = _bracket(s, i)
            # [datasource].[field]: the datasource part is dropped, the field is what counts
            k = _skip_comments(s, i, False)
            if k < len(s) and s[k] == "." and k + 1 < len(s) and s[k + 1] == "[":
                name2, i = _bracket(s, k + 1)
                toks.append(("field2", name, name2))
            else:
                toks.append(("field", name))
        elif c in "'\"":
            v, i = _quoted(s, i, c)
            toks.append(("str", v))
        elif c == "#":
            m = _HASHDATE.match(s, i)
            if not m:
                raise FormulaError("bad date literal")
            toks.append(("date", m.group(1).strip()))
            i = m.end()
        elif c.isdigit() or (c == "." and i + 1 < len(s) and s[i + 1].isdigit()):
            m = _NUM.match(s, i)
            toks.append(("num", m.group(0)))
            i = m.end()
        elif c.isalpha() or c == "_":
            m = _WORD.match(s, i)
            toks.append(("word", m.group(0)))
            i = m.end()
        else:
            for op in ("==", "!=", "<>", "<=", ">=", "&&", "||"):
                if s.startswith(op, i):
                    toks.append(("op", op))
                    i += 2
                    break
            else:
                if c in "+-*/%^=<>(),{}:":
                    toks.append(("op", c))
                    i += 1
                else:
                    raise FormulaError("unexpected character " + c)
    toks.append(("end",))
    return toks


def lex_dax(s):
    toks, i = [], 0
    while True:
        i = _skip_comments(s, i, True)
        if i >= len(s):
            break
        c = s[i]
        if c == "'":
            tname, i = _quoted(s, i, "'")
            k = _skip_comments(s, i, True)
            if k < len(s) and s[k] == "[":
                col, i = _bracket(s, k)
                toks.append(("col", tname, col))
            else:
                toks.append(("table", tname))
        elif c == "[":
            name, i = _bracket(s, i)
            toks.append(("bracket", name))
        elif c == '"':
            v, i = _quoted(s, i, '"')
            toks.append(("str", v))
        elif c.isdigit() or (c == "." and i + 1 < len(s) and s[i + 1].isdigit()):
            m = _NUM.match(s, i)
            toks.append(("num", m.group(0)))
            i = m.end()
        elif c.isalpha() or c == "_":
            m = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*").match(s, i)
            w = m.group(0)
            i = m.end()
            k = _skip_comments(s, i, True)
            if k < len(s) and s[k] == "[":
                col, i = _bracket(s, k)
                toks.append(("col", w, col))
            else:
                toks.append(("word", w))
        else:
            for op in ("==", "<>", "<=", ">=", "&&", "||"):
                if s.startswith(op, i):
                    toks.append(("op", op))
                    i += 2
                    break
            else:
                if c in "+-*/^&=<>(),{}":
                    toks.append(("op", c))
                    i += 1
                else:
                    raise FormulaError("unexpected character " + c)
    toks.append(("end",))
    return toks


# ------------------------------------------------------------------ parsers
class _P:
    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self, k=0):
        return self.t[min(self.i + k, len(self.t) - 1)]

    def next(self):
        tok = self.t[self.i]
        self.i += 1
        return tok

    def isop(self, op, k=0):
        tok = self.peek(k)
        return tok[0] == "op" and tok[1] == op

    def isword(self, *words, k=0):
        tok = self.peek(k)
        return tok[0] == "word" and tok[1].upper() in words

    def expect_op(self, op):
        if not self.isop(op):
            raise FormulaError("expected " + op)
        self.next()

    def expect_word(self, w):
        if not self.isword(w):
            raise FormulaError("expected " + w)
        self.next()


def _unparen(node):
    """A whole argument in parentheses: the parentheses add nothing."""
    while node[0] == "paren":
        node = node[1]
    return node


# Tableau precedence, loosest first
_T_LEVELS = [("OR",), ("AND",), ("NOT",), ("=", "==", "!=", "<>", "<", ">", "<=", ">="), ("+", "-"), ("*", "/", "%"), ("^",)]


def parse_tableau(text):
    p = _P(lex_tableau(text))
    node = _t_expr(p, 0)
    if p.peek()[0] != "end":
        raise FormulaError("unexpected text after the expression")
    return node


def _t_binop(p, level):
    ops = _T_LEVELS[level]
    tok = p.peek()
    if tok[0] == "op" and tok[1] in ops:
        return tok[1]
    if tok[0] == "word" and tok[1].upper() in ops:
        return tok[1].upper()
    # && and || are accepted by Tableau too
    if level == 0 and p.isop("||"):
        return "OR"
    if level == 1 and p.isop("&&"):
        return "AND"
    return None


def _t_expr(p, level):
    if level >= len(_T_LEVELS):
        return _t_unary(p)
    if _T_LEVELS[level] == ("NOT",):
        if p.isword("NOT"):
            p.next()
            return ("un", "NOT", _t_expr(p, level))
        return _t_expr(p, level + 1)
    left = _t_expr(p, level + 1)
    while True:
        op = _t_binop(p, level)
        if not op:
            return left
        p.next()
        op = {"==": "=", "!=": "<>"}.get(op, op)
        left = ("bin", op, left, _t_expr(p, level + 1))


def _t_unary(p):
    if p.isop("-"):
        p.next()
        return ("un", "-", _t_unary(p))
    if p.isop("+"):
        p.next()
        return _t_unary(p)
    return _t_atom(p)


def _t_atom(p):
    tok = p.next()
    kind = tok[0]
    if kind == "num":
        return ("num", tok[1])
    if kind == "str":
        return ("str", tok[1])
    if kind == "date":
        return ("date", tok[1])
    if kind == "field":
        return ("field", tok[1])
    if kind == "field2":
        if tok[1] == "Parameters":
            return ("param", tok[2])
        return ("field", tok[2])
    if kind == "op" and tok[1] == "(":
        e = _t_expr(p, 0)
        p.expect_op(")")
        return ("paren", e)
    if kind == "op" and tok[1] == "{":
        return _t_lod(p)
    if kind == "word":
        w = tok[1].upper()
        if w in ("TRUE", "FALSE"):
            return ("bool", w == "TRUE")
        if w == "NULL":
            return ("null",)
        if w == "IF":
            return _t_if(p)
        if w == "CASE":
            return _t_case(p)
        if p.isop("("):
            p.next()
            args = []
            if not p.isop(")"):
                while True:
                    args.append(_unparen(_t_expr(p, 0)))
                    if p.isop(","):
                        p.next()
                        continue
                    break
            p.expect_op(")")
            return ("call", w, args)
        raise FormulaError("unknown word " + tok[1])
    raise FormulaError("unexpected token")


def _t_if(p):
    branches = [(_t_expr(p, 0), None)]
    p.expect_word("THEN")
    branches[0] = (branches[0][0], _t_expr(p, 0))
    other = None
    while True:
        if p.isword("ELSEIF"):
            p.next()
            c = _t_expr(p, 0)
            p.expect_word("THEN")
            branches.append((c, _t_expr(p, 0)))
        elif p.isword("ELSE"):
            p.next()
            other = _t_expr(p, 0)
        else:
            break
    p.expect_word("END")
    return ("if", branches, other)


def _t_case(p):
    subject = _t_expr(p, 0)
    whens, other = [], None
    while p.isword("WHEN"):
        p.next()
        w = _t_expr(p, 0)
        p.expect_word("THEN")
        whens.append((w, _t_expr(p, 0)))
    if p.isword("ELSE"):
        p.next()
        other = _t_expr(p, 0)
    p.expect_word("END")
    return ("case", subject, whens, other)


def _t_lod(p):
    kind = "TABLE"
    dims = []
    if p.isword("FIXED", "INCLUDE", "EXCLUDE"):
        kind = p.next()[1].upper()
        if not p.isop(":"):
            while True:
                dims.append(_t_expr(p, 0))
                if p.isop(","):
                    p.next()
                    continue
                break
        p.expect_op(":")
    e = _unparen(_t_expr(p, 0))
    p.expect_op("}")
    return ("lod", kind, dims, e)


# DAX precedence, loosest first. NOT is a function in DAX but "NOT x" is accepted too.
_D_LEVELS = [("||",), ("&&",), ("NOT",), ("=", "==", "<>", "<", ">", "<=", ">=", "IN"), ("&",), ("+", "-"), ("*", "/"), ("^",)]


def parse_dax(text):
    p = _P(lex_dax(text))
    node = _d_top(p)
    if p.peek()[0] != "end":
        raise FormulaError("unexpected text after the expression")
    return node


def _d_top(p):
    if p.isword("VAR"):
        binds = []
        while p.isword("VAR"):
            p.next()
            tok = p.next()
            if tok[0] != "word":
                raise FormulaError("VAR needs a name")
            p.expect_op("=")
            binds.append((tok[1], _d_top(p)))
        p.expect_word("RETURN")
        return ("var", binds, _d_top(p))
    return _d_expr(p, 0)


def _d_expr(p, level):
    if level >= len(_D_LEVELS):
        return _d_unary(p)
    if _D_LEVELS[level] == ("NOT",):
        if p.isword("NOT") and not p.isop("(", k=1):
            p.next()
            return ("un", "NOT", _d_expr(p, level))
        return _d_expr(p, level + 1)
    left = _d_expr(p, level + 1)
    while True:
        tok = p.peek()
        op = None
        if tok[0] == "op" and tok[1] in _D_LEVELS[level]:
            op = tok[1]
        elif tok[0] == "word" and tok[1].upper() in _D_LEVELS[level]:
            op = tok[1].upper()
        if not op:
            return left
        p.next()
        op = {"==": "="}.get(op, op)
        left = ("bin", op, left, _d_expr(p, level + 1))


def _d_unary(p):
    if p.isop("-"):
        p.next()
        return ("un", "-", _d_unary(p))
    if p.isop("+"):
        p.next()
        return _d_unary(p)
    return _d_atom(p)


def _d_atom(p):
    tok = p.next()
    kind = tok[0]
    if kind == "num":
        return ("num", tok[1])
    if kind == "str":
        return ("str", tok[1])
    if kind == "col":
        return ("col", tok[1], tok[2])
    if kind == "bracket":
        return ("meas", tok[1])
    if kind == "table":
        return ("table", tok[1])
    if kind == "op" and tok[1] == "(":
        e = _d_top(p)
        p.expect_op(")")
        return ("paren", e)
    if kind == "op" and tok[1] == "{":
        items = []
        if not p.isop("}"):
            while True:
                items.append(_d_top(p))
                if p.isop(","):
                    p.next()
                    continue
                break
        p.expect_op("}")
        return ("set", items)
    if kind == "word":
        w = tok[1]
        if p.isop("("):
            p.next()
            args = []
            if not p.isop(")"):
                while True:
                    if p.isop(","):          # an empty argument, as in FORMAT(x, )
                        args.append(("null",))
                    else:
                        args.append(_unparen(_d_top(p)))
                    if p.isop(","):
                        p.next()
                        continue
                    break
            p.expect_op(")")
            up = w.upper()
            if up in ("TRUE", "FALSE") and not args:
                return ("bool", up == "TRUE")
            if up == "BLANK" and not args:
                return ("null",)
            return ("call", up, args)
        # a bare word is a variable or a table name
        return ("id", w)
    raise FormulaError("unexpected token")


# ------------------------------------------------------------------ shared helpers
LEVELS = {"auto": 0, "review": 1, "manual": 2}


class Notes:
    """Collects the level and the reasons (English and Portuguese) for one translation."""

    def __init__(self):
        self.level = "auto"
        self.why = []

    def flag(self, level, en, pt):
        if LEVELS[level] > LEVELS[self.level]:
            self.level = level
        if (en, pt) not in [(w["en"], w["pt"]) for w in self.why]:
            self.why.append({"level": level, "en": en, "pt": pt})


def walk(node):
    yield node
    if not isinstance(node, tuple) or not node:
        return
    for part in node[1:]:
        if isinstance(part, tuple):
            yield from walk(part)
        elif isinstance(part, list):
            for x in part:
                if isinstance(x, tuple) and x and isinstance(x[0], str):
                    yield from walk(x)
                elif isinstance(x, tuple):
                    for y in x:
                        if isinstance(y, tuple):
                            yield from walk(y)


T_AGG = {"SUM", "AVG", "COUNT", "COUNTD", "MEDIAN", "ATTR", "STDEV", "STDEVP", "VAR", "VARP", "PERCENTILE", "COLLECT"}
T_TABLE_CALC = {"RUNNING_SUM", "RUNNING_AVG", "RUNNING_MIN", "RUNNING_MAX", "RUNNING_COUNT", "WINDOW_SUM", "WINDOW_AVG",
                "WINDOW_MIN", "WINDOW_MAX", "WINDOW_COUNT", "WINDOW_MEDIAN", "WINDOW_STDEV", "WINDOW_VAR",
                "WINDOW_PERCENTILE", "WINDOW_CORR", "WINDOW_COVAR", "INDEX", "FIRST", "LAST", "SIZE", "LOOKUP",
                "PREVIOUS_VALUE", "RANK", "RANK_DENSE", "RANK_MODIFIED", "RANK_PERCENTILE", "RANK_UNIQUE", "TOTAL",
                "SCRIPT_REAL", "SCRIPT_STR", "SCRIPT_INT", "SCRIPT_BOOL", "MODEL_EXTENSION_REAL", "MODEL_PERCENTILE", "MODEL_QUANTILE"}


def tableau_is_agg(node, is_agg_field=lambda name: False):
    """True when a Tableau expression is aggregate (a measure), False when it is row-level."""
    for n in _outside_lod(node):
        if n[0] == "call" and (n[1] in T_AGG or n[1] in T_TABLE_CALC or (n[1] in ("MIN", "MAX") and len(n[2]) == 1)):
            return True
        if n[0] == "field" and is_agg_field(n[1]):
            return True
    return False


def _outside_lod(node):
    """Walk the tree without entering LOD expressions (their inside aggregates do not make the outside one)."""
    yield node
    if node[0] == "lod":
        return
    for part in node[1:]:
        if isinstance(part, tuple):
            yield from _outside_lod(part)
        elif isinstance(part, list):
            for x in part:
                if isinstance(x, tuple) and x and isinstance(x[0], str):
                    yield from _outside_lod(x)
                elif isinstance(x, tuple):
                    for y in x:
                        if isinstance(y, tuple):
                            yield from _outside_lod(y)


def q_dax_table(name):
    return "'" + name.replace("'", "''") + "'"


def q_dax_col(name):
    return "[" + name.replace("]", "]]") + "]"


def q_dax_str(s):
    return '"' + s.replace('"', '""') + '"'


def q_tab_field(name):
    return "[" + name.replace("]", "]]") + "]"


def q_tab_str(s):
    return "'" + s.replace("'", "''") + "'"


# ------------------------------------------------------------------ Tableau -> DAX
class TabToDax:
    """Translate one Tableau calculation to DAX.

    fields: {name: {"table", "out" (column/measure name on the Power BI side), "kind": column|rowcalc|aggcalc|param, "type"}}
    home: the table the calculation lives in (its calculated column table, or its measure's home table).
    """

    DATEPART = {"year": "YEAR", "month": "MONTH", "day": "DAY", "quarter": "QUARTER", "hour": "HOUR", "minute": "MINUTE",
                "second": "SECOND", "weekday": "WEEKDAY", "week": "WEEKNUM"}
    DAX_UNIT = {"year": "YEAR", "quarter": "QUARTER", "month": "MONTH", "week": "WEEK", "day": "DAY", "hour": "HOUR",
                "minute": "MINUTE", "second": "SECOND"}

    def __init__(self, fields, home, relations=None):
        self.fields = fields
        self.home = home
        self.relations = relations or {}
        self.n = Notes()
        self.lods = []        # FIXED expressions hoisted to calculated columns: (name, dax)
        self.measure = False

    # ---- types, for + on strings and for division
    def typ(self, node):
        k = node[0]
        if k == "paren":
            return self.typ(node[1])
        if k == "str":
            return "string"
        if k in ("num",):
            return "real" if "." in node[1] else "integer"
        if k == "bool":
            return "boolean"
        if k == "date":
            return "date"
        if k == "field":
            f = self.fields.get(node[1])
            return f.get("type", "real") if f else "real"
        if k == "call":
            name = node[1]
            if name in ("STR", "LEFT", "RIGHT", "MID", "UPPER", "LOWER", "TRIM", "LTRIM", "RTRIM", "REPLACE", "SPACE",
                        "DATENAME", "ATTR", "SPLIT", "CHAR"):
                return "string" if name != "ATTR" else self.typ(node[2][0]) if node[2] else "string"
            if name in ("IFNULL", "ZN", "MIN", "MAX", "IIF") and node[2]:
                return self.typ(node[2][-1] if name == "IIF" else node[2][0])
            if name in ("DATE", "DATETIME", "DATETRUNC", "DATEADD", "TODAY", "NOW", "MAKEDATE", "MAKEDATETIME"):
                return "date"
            return "real"
        if k == "if":
            return self.typ(node[1][0][1])
        if k == "case":
            return self.typ(node[2][0][1]) if node[2] else "real"
        if k == "bin":
            if node[1] == "+":
                a, b = self.typ(node[2]), self.typ(node[3])
                return "string" if "string" in (a, b) else "real"
            if node[1] in ("=", "<>", "<", ">", "<=", ">=", "AND", "OR"):
                return "boolean"
            return "real"
        if k == "un":
            return "boolean" if node[1] == "NOT" else self.typ(node[2])
        return "real"

    def ref(self, name, in_agg):
        f = self.fields.get(name)
        if not f:
            self.n.flag("manual", f"Field [{name}] was not found in the data source.", f"O campo [{name}] não foi encontrado na fonte de dados.")
            return q_dax_col(name)
        if f["kind"] == "param" and f.get("whatif"):
            return q_dax_col(f["out"])
        if f["kind"] == "param":
            self.n.flag("review", f"Parameter [{f['out']}] became a fixed value in the model. Make it a what-if parameter if people change it.",
                        f"O parâmetro [{f['out']}] virou um valor fixo no modelo. Transforme em parâmetro hipotético se as pessoas o alteram.")
            return q_dax_col(f["out"])
        if f["kind"] == "aggcalc":
            self.measure = True
            return q_dax_col(f["out"])
        col = q_dax_table(f["table"]) + q_dax_col(f["out"])
        if f["table"] != self.home and not in_agg:
            self.n.flag("review", f"[{name}] comes from table {f['table']} and is read through RELATED: the relationship must run many-to-one towards it.",
                        f"[{name}] vem da tabela {f['table']} e é lido com RELATED: a relação precisa ser de muitos para um em direção a ela.")
            return f"RELATED({col})"
        return col

    def fields_in(self, node):
        return [n[1] for n in walk(node) if n[0] == "field"]

    def iter_table(self, node):
        tables = [self.fields[f]["table"] for f in self.fields_in(node) if f in self.fields and self.fields[f]["kind"] in ("column", "rowcalc")]
        if not tables:
            return self.home
        # the table most fields come from is the one to iterate; the others are read with RELATED
        return max(set(tables), key=tables.count)

    def run(self, node):
        return self.x(node, False)

    def x(self, node, in_agg):
        k = node[0]
        if k == "paren":
            inner = self.x(node[1], in_agg)
            return inner if isinstance(inner, tuple) else "(" + inner + ")"
        if k == "num":
            return node[1]
        if k == "str":
            return q_dax_str(node[1])
        if k == "bool":
            return "TRUE()" if node[1] else "FALSE()"
        if k == "null":
            return "BLANK()"
        if k == "date":
            m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", node[1])
            if m:
                return f"DATE({int(m.group(1))}, {int(m.group(2))}, {int(m.group(3))})"
            self.n.flag("review", f"Date literal #{node[1]}# was read as text.", f"A data literal #{node[1]}# foi lida como texto.")
            return f"DATEVALUE({q_dax_str(node[1])})"
        if k == "field":
            return self.ref(node[1], in_agg)
        if k == "param":
            return self.ref(node[1], in_agg) if node[1] in self.fields else q_dax_col(node[1])
        if k == "un":
            if node[1] == "NOT":
                return f"NOT ({self.x(node[2], in_agg)})"
            return f"-{self.x(node[2], in_agg)}"
        if k == "bin":
            return self.binop(node, in_agg)
        if k == "if":
            if len(node[1]) == 1:
                c, v = node[1][0]
                return f"IF({self.x(c, in_agg)}, {self.x(v, in_agg)}" + (f", {self.x(node[2], in_agg)})" if node[2] else ")")
            parts = ["TRUE()"]
            for c, v in node[1]:
                parts += [self.x(c, in_agg), self.x(v, in_agg)]
            if node[2]:
                parts.append(self.x(node[2], in_agg))
            return "SWITCH(" + ", ".join(parts) + ")"
        if k == "case":
            parts = [self.x(node[1], in_agg)]
            for w, t in node[2]:
                parts += [self.x(w, in_agg), self.x(t, in_agg)]
            if node[3]:
                parts.append(self.x(node[3], in_agg))
            return "SWITCH(" + ", ".join(parts) + ")"
        if k == "lod":
            return self.lod(node, in_agg)
        if k == "call":
            return self.call(node, in_agg)
        raise FormulaError("cannot translate " + k)

    def binop(self, node, in_agg):
        op, l, r = node[1], node[2], node[3]
        a, b = self.x(l, in_agg), self.x(r, in_agg)
        if op == "+" and "string" in (self.typ(l), self.typ(r)):
            return f"{a} & {b}"
        if op == "/":
            # Tableau returns NULL on division by zero; DIVIDE returns BLANK, the same thing on a report
            return f"DIVIDE({a}, {b})"
        if op == "%":
            self.n.flag("review", "Tableau % keeps the sign of the left number; DAX MOD keeps the sign of the right one. Same result for positive numbers.",
                        "O % do Tableau mantém o sinal do número da esquerda; o MOD do DAX mantém o do número da direita. Mesmo resultado para números positivos.")
            return f"MOD({a}, {b})"
        if op == "^":
            return f"POWER({a}, {b})"
        if op == "AND":
            return f"({a} && {b})"
        if op == "OR":
            return f"({a} || {b})"
        if op in ("=", "<>") and (l[0] == "null" or r[0] == "null"):
            other = a if r[0] == "null" else b
            return f"ISBLANK({other})" if op == "=" else f"NOT ISBLANK({other})"
        return f"{a} {op} {b}"

    def agg(self, dax_fn, dax_x, arg, in_agg):
        # SUM([Sales]) -> SUM('T'[Sales]);  SUM([a]*[b]) -> SUMX('T', ...)
        self.measure = True
        if arg[0] == "field":
            f = self.fields.get(arg[1])
            if f and f["kind"] in ("column", "rowcalc"):
                return f"{dax_fn}({q_dax_table(f['table'])}{q_dax_col(f['out'])})"
            if f and f["kind"] == "aggcalc":
                self.n.flag("manual", f"Aggregating [{arg[1]}], which is already an aggregate, is not valid.",
                            f"Agregar [{arg[1]}], que já é uma agregação, não é válido.")
        if arg[0] == "lod":
            col = self.lod(arg, True, as_column=True)
            if col:
                return f"{dax_fn}({col})"
        t = self.iter_table(arg)
        old, self.home = self.home, t
        inner = self.x(arg, False)
        self.home = old
        return f"{dax_x}({q_dax_table(t)}, {inner})"

    def lod(self, node, in_agg, as_column=False):
        kind, dims, e = node[1], node[2], node[3]
        if kind in ("FIXED", "TABLE"):
            # a FIXED value is computed once per combination of the dimensions and repeated on each row:
            # a calculated column with ALLEXCEPT does exactly that, ignoring report filters as FIXED does
            t = self.iter_table(e)
            dim_cols = []
            for d in dims:
                if d[0] != "field" or d[1] not in self.fields:
                    self.n.flag("manual", "A FIXED dimension that is not a plain field needs to be rebuilt by hand.",
                                "Uma dimensão do FIXED que não é um campo simples precisa ser refeita à mão.")
                    return "BLANK()"
                f = self.fields[d[1]]
                if f["table"] != t:
                    self.n.flag("review", "FIXED uses a dimension from another table: check the relationship it goes through.",
                                "O FIXED usa uma dimensão de outra tabela: confira a relação usada.")
                dim_cols.append(q_dax_table(f["table"]) + q_dax_col(f["out"]))
            sub = TabToDax(self.fields, t)
            inner = sub.x(e, False)
            for w in sub.n.why:
                self.n.flag(w["level"], w["en"], w["pt"])
            filt = f"ALLEXCEPT({q_dax_table(t)}, {', '.join(dim_cols)})" if dim_cols else f"ALL({q_dax_table(t)})"
            dax = f"CALCULATE({inner}, {filt})"
            self.n.flag("review", "FIXED became a calculated column (computed per row, without report filters). Tableau context filters, if any, are not applied: compare the totals.",
                        "O FIXED virou uma coluna calculada (calculada por linha, sem os filtros do relatório). Filtros de contexto do Tableau, se houver, não são aplicados: compare os totais.")
            name = f"LOD {len(self.lods) + 1}"
            self.lods.append({"table": t, "name": name, "dax": dax})
            col = q_dax_table(t) + q_dax_col(name)
            return col if (as_column or in_agg or self.home == t) else f"RELATED({col})"
        if kind == "INCLUDE" and dims:
            self.n.flag("review", "INCLUDE was rebuilt as an iterator over the added dimension (AVERAGEX/SUMX over VALUES). It matches when the view does not already show that dimension.",
                        "O INCLUDE foi refeito como um iterador sobre a dimensão incluída (AVERAGEX/SUMX sobre VALUES). Bate quando a visualização ainda não mostra essa dimensão.")
            self.measure = True
            d = dims[0]
            f = self.fields.get(d[1]) if d[0] == "field" else None
            if not f or len(dims) > 1:
                self.n.flag("manual", "INCLUDE with more than one dimension needs to be rebuilt with SUMMARIZE.",
                            "INCLUDE com mais de uma dimensão precisa ser refeito com SUMMARIZE.")
                return "BLANK()"
            return ("__include__", q_dax_table(f["table"]) + q_dax_col(f["out"]), self.x(e, False))
        self.measure = True
        if kind == "EXCLUDE" and dims and all(d[0] == "field" and self.fields.get(d[1], {}).get("kind") == "column" for d in dims):
            cols = ", ".join(q_dax_table(self.fields[d[1]]["table"]) + q_dax_col(self.fields[d[1]]["out"]) for d in dims)
            self.n.flag("review", "EXCLUDE became CALCULATE(..., REMOVEFILTERS(...)): it matches when the excluded columns are on the visual or in a slicer.",
                        "O EXCLUDE virou CALCULATE(..., REMOVEFILTERS(...)): bate quando as colunas excluídas estão no visual ou numa segmentação.")
            return f"CALCULATE({self.x(e, False)}, REMOVEFILTERS({cols}))"
        self.n.flag("manual", "EXCLUDE depends on the dimensions shown in each view. Rebuild it with CALCULATE and REMOVEFILTERS on the excluded columns.",
                    "O EXCLUDE depende das dimensões mostradas em cada visualização. Refaça com CALCULATE e REMOVEFILTERS nas colunas excluídas.")
        return "BLANK()"

    def call(self, node, in_agg):
        name, args = node[1], node[2]
        X = lambda i: self.x(args[i], in_agg)
        n = len(args)
        aggs = {"SUM": ("SUM", "SUMX"), "AVG": ("AVERAGE", "AVERAGEX"), "MEDIAN": ("MEDIAN", "MEDIANX"),
                "STDEV": ("STDEV.S", "STDEVX.S"), "STDEVP": ("STDEV.P", "STDEVX.P"), "VAR": ("VAR.S", "VARX.S"),
                "VARP": ("VAR.P", "VARX.P"), "MIN": ("MIN", "MINX"), "MAX": ("MAX", "MAXX")}
        if name in aggs and n == 1:
            a = args[0]
            if a[0] == "lod" and a[1] == "INCLUDE":
                inc = self.lod(a, True)
                if isinstance(inc, tuple):
                    xfn = aggs[name][1]
                    return f"{xfn}(VALUES({inc[1]}), CALCULATE({inc[2]}))"
                return inc
            return self.agg(aggs[name][0], aggs[name][1], a, in_agg)
        if name in ("MIN", "MAX") and n == 2:
            return f"{name}({X(0)}, {X(1)})"
        if name == "COUNT" and n == 1:
            return self.agg("COUNT", "COUNTX", args[0], in_agg)
        if name == "COUNTD" and n == 1:
            self.measure = True
            if args[0][0] == "field" and args[0][1] in self.fields and self.fields[args[0][1]]["kind"] in ("column", "rowcalc"):
                f = self.fields[args[0][1]]
                return f"DISTINCTCOUNT({q_dax_table(f['table'])}{q_dax_col(f['out'])})"
            t = self.iter_table(args[0])
            return f"COUNTROWS(DISTINCT(SELECTCOLUMNS({q_dax_table(t)}, \"v\", {self.x(args[0], False)})))"
        if name == "ATTR" and n == 1:
            self.measure = True
            self.n.flag("review", "ATTR shows * when there is more than one value; SELECTEDVALUE shows blank.",
                        "O ATTR mostra * quando há mais de um valor; o SELECTEDVALUE mostra vazio.")
            return f"SELECTEDVALUE({self.x(args[0], True)})"
        if name == "TOTAL" and n == 1:
            self.measure = True
            self.n.flag("review", "TOTAL became CALCULATE(..., ALLSELECTED()). It matches when the table calculation runs across the whole view.",
                        "O TOTAL virou CALCULATE(..., ALLSELECTED()). Bate quando o cálculo de tabela percorre a visualização inteira.")
            return f"CALCULATE({X(0)}, ALLSELECTED())"
        if name in T_TABLE_CALC:
            self.measure = True
            self.n.flag("manual", f"{name} is a table calculation: its result depends on the layout of each sheet. Rebuild it with a visual calculation or WINDOW/OFFSET in DAX.",
                        f"{name} é um cálculo de tabela: o resultado depende do layout de cada planilha. Refaça com um cálculo visual ou WINDOW/OFFSET no DAX.")
            return "BLANK()"
        simple = {"ABS": "ABS", "ROUND": "ROUND", "SQRT": "SQRT", "EXP": "EXP", "LN": "LN", "SIGN": "SIGN", "POWER": "POWER",
                  "UPPER": "UPPER", "LOWER": "LOWER", "TRIM": "TRIM", "LEN": "LEN", "LEFT": "LEFT", "RIGHT": "RIGHT",
                  "MID": "MID", "YEAR": "YEAR", "MONTH": "MONTH", "DAY": "DAY", "QUARTER": "QUARTER", "TODAY": "TODAY",
                  "NOW": "NOW", "PI": "PI", "SIN": "SIN", "COS": "COS", "TAN": "TAN", "ASIN": "ASIN", "ACOS": "ACOS",
                  "ATAN": "ATAN", "DEGREES": "DEGREES", "RADIANS": "RADIANS", "IIF": "IF", "CHAR": "UNICHAR",
                  "ASCII": "UNICODE", "MAKEDATE": "DATE"}
        if name in simple:
            if name == "ROUND" and n == 1:
                return f"ROUND({X(0)}, 0)"
            if name == "IIF" and n == 4:
                self.n.flag("review", "The fourth IIF argument (value when unknown) was dropped.", "O quarto argumento do IIF (valor quando desconhecido) foi descartado.")
                return f"IF({X(0)}, {X(1)}, {X(2)})"
            if name == "MID" and n == 2:
                return f"MID({X(0)}, {X(1)}, LEN({X(0)}))"
            return f"{simple[name]}(" + ", ".join(X(i) for i in range(n)) + ")"
        if name == "LOG":
            return f"LOG({X(0)}, {X(1)})" if n == 2 else f"LOG10({X(0)})"
        if name == "ZN":
            return f"COALESCE({X(0)}, 0)"
        if name == "IFNULL":
            return f"COALESCE({X(0)}, {X(1)})"
        if name == "ISNULL":
            return f"ISBLANK({X(0)})"
        if name == "FLOOR":
            return f"ROUNDDOWN({X(0)}, 0)" if self.typ(args[0]) == "integer" else f"FLOOR({X(0)}, 1)"
        if name == "CEILING":
            return f"CEILING({X(0)}, 1)"
        if name == "DIV":
            return f"QUOTIENT({X(0)}, {X(1)})"
        if name == "INT":
            return f"TRUNC({X(0)})"
        if name == "FLOAT":
            return f"CONVERT({X(0)}, DOUBLE)"
        if name == "STR":
            return f"FORMAT({X(0)}, \"General Number\")" if self.typ(args[0]) not in ("string", "date") else f"FORMAT({X(0)}, \"General\")"
        if name == "CONTAINS":
            return f"CONTAINSSTRING({X(0)}, {X(1)})"
        if name == "STARTSWITH":
            return f"LEFT({X(0)}, LEN({X(1)})) = {X(1)}"
        if name == "ENDSWITH":
            return f"RIGHT({X(0)}, LEN({X(1)})) = {X(1)}"
        if name == "REPLACE":
            return f"SUBSTITUTE({X(0)}, {X(1)}, {X(2)})"
        if name == "FIND":
            # Tableau: FIND(string, substring) -> 0 when missing; DAX: FIND(find, within, start, not found)
            start = X(2) if n > 2 else "1"
            return f"FIND({X(1)}, {X(0)}, {start}, 0)"
        if name == "LTRIM" or name == "RTRIM":
            self.n.flag("review", f"{name} became TRIM, which also removes inner repeated spaces.", f"{name} virou TRIM, que também remove espaços repetidos no meio.")
            return f"TRIM({X(0)})"
        if name == "SPACE":
            return f"REPT(\" \", {X(0)})"
        if name in ("DATEPART", "DATENAME") and n >= 2 and args[0][0] == "str":
            part = args[0][1].lower()
            if name == "DATENAME" and part in ("month", "weekday"):
                return f"FORMAT({X(1)}, \"{'mmmm' if part == 'month' else 'dddd'}\")"
            fn = self.DATEPART.get(part)
            if fn:
                if part == "weekday":
                    return f"WEEKDAY({X(1)}, 1)"
                return f"{fn}({X(1)})" if name == "DATEPART" else f"FORMAT({fn}({X(1)}), \"0\")"
        if name == "DATETRUNC" and n >= 2 and args[0][0] == "str":
            part = args[0][1].lower()
            d = X(1)
            if part == "year":
                return f"DATE(YEAR({d}), 1, 1)"
            if part == "quarter":
                return f"DATE(YEAR({d}), (QUARTER({d}) - 1) * 3 + 1, 1)"
            if part == "month":
                return f"DATE(YEAR({d}), MONTH({d}), 1)"
            if part == "day":
                return f"DATE(YEAR({d}), MONTH({d}), DAY({d}))"
            if part == "week":
                self.n.flag("review", "DATETRUNC('week') uses Sunday as the first day here; check your Tableau week start.",
                            "DATETRUNC('week') usa domingo como primeiro dia aqui; confira o início da semana no Tableau.")
                return f"{d} - WEEKDAY({d}, 1) + 1"
        if name == "DATEADD" and n == 3 and args[0][0] == "str":
            part = args[0][1].lower()
            if part in ("month", "year", "quarter"):
                mult = {"month": "", "year": "12 * ", "quarter": "3 * "}[part]
                return f"EDATE({X(2)}, {mult}{X(1)})"
            if part == "day":
                return f"{X(2)} + {X(1)}"
            if part == "week":
                return f"{X(2)} + 7 * {X(1)}"
        if name == "DATEDIFF" and n >= 3 and args[0][0] == "str":
            unit = self.DAX_UNIT.get(args[0][1].lower())
            if unit:
                if unit == "WEEK":
                    self.n.flag("review", "DATEDIFF in weeks counts week boundaries differently in the two tools.", "O DATEDIFF em semanas conta as viradas de semana de forma diferente nas duas ferramentas.")
                return f"DATEDIFF({X(1)}, {X(2)}, {unit})"
        if name == "MAKEDATETIME":
            return f"{X(0)} + {X(1)}"
        if name in ("DATE", "DATETIME"):
            self.n.flag("review", f"{name}() converted with DATEVALUE: check the text format of the dates.", f"{name}() convertido com DATEVALUE: confira o formato do texto das datas.")
            return f"DATEVALUE({X(0)})" if self.typ(args[0]) == "string" else X(0)
        if name == "ISDATE":
            return f"NOT ISERROR(DATEVALUE({X(0)}))"
        if name == "SPLIT" and n == 3:
            self.n.flag("review", "SPLIT was rebuilt with PATHITEM, which only works with a one-character separator.", "O SPLIT foi refeito com PATHITEM, que só funciona com separador de um caractere.")
            return f"PATHITEM(SUBSTITUTE({X(0)}, {X(1)}, \"|\"), {X(2)})"
        if name in ("REGEXP_MATCH", "REGEXP_EXTRACT", "REGEXP_REPLACE", "REGEXP_EXTRACT_NTH"):
            self.n.flag("manual", f"{name}: DAX has no regular expressions. Move it to Power Query or to the database.",
                        f"{name}: o DAX não tem expressões regulares. Leve para o Power Query ou para o banco.")
            return "BLANK()"
        if name == "USERNAME" and n == 0:
            self.n.flag("review", "USERNAME() became USERPRINCIPALNAME(), the sign-in e-mail in Power BI. Tableau gives the Tableau user name: "
                                  "check that the values you compare it with match. If it filters rows, make it a row-level security role.",
                        "USERNAME() virou USERPRINCIPALNAME(), o e-mail de login no Power BI. O Tableau dá o nome de usuário do Tableau: "
                        "confira se os valores comparados batem. Se ele filtra linhas, transforme em papel de segurança por linha.")
            return "USERPRINCIPALNAME()"
        if name == "PERCENTILE" and n == 2 and args[0][0] == "field" and self.fields.get(args[0][1], {}).get("kind") == "column":
            self.measure = True
            f = self.fields[args[0][1]]
            return f"PERCENTILE.INC({q_dax_table(f['table'])}{q_dax_col(f['out'])}, {X(1)})"
        if name in ("USERNAME", "FULLNAME", "USERDOMAIN", "ISMEMBEROF", "ISUSERNAME", "ISFULLNAME"):
            self.n.flag("manual", f"{name} is user security. In Power BI it becomes a row-level security role with USERPRINCIPALNAME().",
                        f"{name} é segurança por usuário. No Power BI vira um papel de segurança por linha com USERPRINCIPALNAME().")
            return "USERPRINCIPALNAME()"
        if name.startswith("RAWSQL"):
            self.n.flag("manual", "RAWSQL sends SQL straight to the database: move it into the source query.", "RAWSQL manda SQL direto ao banco: leve para a consulta de origem.")
            return "BLANK()"
        self.n.flag("manual", f"No DAX translation for {name}().", f"Sem tradução para DAX de {name}().")
        return "BLANK()"


def tableau_to_dax(formula, fields, home):
    """Returns {"dax", "measure", "level", "why", "lods"}."""
    try:
        tree = parse_tableau(formula)
    except FormulaError as e:
        return {"dax": "BLANK()", "measure": False, "level": "manual", "lods": [],
                "why": [{"level": "manual", "en": f"Could not read the formula ({e}).", "pt": f"Não foi possível ler a fórmula ({e})."}]}
    tr = TabToDax(fields, home)
    try:
        dax = tr.run(tree)
        if isinstance(dax, tuple):
            # INCLUDE outside of an aggregate: show it as the sum over the dimension
            dax = f"SUMX(VALUES({dax[1]}), CALCULATE({dax[2]}))"
    except FormulaError as e:
        tr.n.flag("manual", f"Could not translate ({e}).", f"Não foi possível traduzir ({e}).")
        dax = "BLANK()"
    is_measure = tr.measure or tableau_is_agg(tree, lambda nm: fields.get(nm, {}).get("kind") == "aggcalc")
    if tr.n.level == "manual":
        return {"dax": "BLANK()", "draft": dax, "measure": is_measure, "level": "manual", "why": tr.n.why, "lods": []}
    return {"dax": dax, "measure": is_measure, "level": tr.n.level, "why": tr.n.why, "lods": tr.lods}


# ------------------------------------------------------------------ DAX -> Tableau
class DaxToTab:
    """Translate one DAX measure or calculated column to a Tableau calculation.

    columns: {(table, col): {"name": Tableau field name, "type"}}; measures: {name: Tableau field name}
    """

    TIME_INTEL = {"SAMEPERIODLASTYEAR", "DATEADD", "DATESYTD", "DATESMTD", "DATESQTD", "TOTALYTD", "TOTALMTD", "TOTALQTD",
                  "PARALLELPERIOD", "PREVIOUSYEAR", "PREVIOUSMONTH", "PREVIOUSQUARTER", "PREVIOUSDAY", "NEXTYEAR",
                  "NEXTMONTH", "DATESINPERIOD", "DATESBETWEEN", "OPENINGBALANCEYEAR", "CLOSINGBALANCEYEAR",
                  "OPENINGBALANCEMONTH", "CLOSINGBALANCEMONTH", "STARTOFYEAR", "ENDOFYEAR", "STARTOFMONTH", "ENDOFMONTH",
                  "FIRSTDATE", "LASTDATE"}
    FILTER_FNS = {"ALL", "ALLEXCEPT", "ALLSELECTED", "REMOVEFILTERS", "KEEPFILTERS", "USERELATIONSHIP", "CROSSFILTER",
                  "FILTER", "VALUES", "DISTINCT", "TREATAS", "SUMMARIZE", "SUMMARIZECOLUMNS", "ADDCOLUMNS", "TOPN",
                  "RANKX", "GENERATE", "CROSSJOIN", "NATURALINNERJOIN", "CALCULATETABLE", "EARLIER", "EARLIEST",
                  "LOOKUPVALUE", "PATH", "PATHITEM", "ISFILTERED", "ISCROSSFILTERED", "HASONEVALUE", "HASONEFILTER",
                  "SELECTEDMEASURE", "WINDOW", "OFFSET", "INDEX", "ROWNUMBER", "RANK", "NAMEOF", "USERPRINCIPALNAME",
                  "USERNAME", "CUSTOMDATA"}

    def __init__(self, columns, measures, home, is_column=False):
        self.columns = columns
        self.measures = measures
        self.home = home
        self.is_column = is_column
        self.n = Notes()
        self.vars = {}
        self.helpers = []          # row-count helper fields the workbook must add

    def colname(self, table, col):
        c = self.columns.get((table, col))
        if not c:
            # case-insensitive match, DAX names are not case sensitive
            for (t, k), v in self.columns.items():
                if t.lower() == table.lower() and k.lower() == col.lower():
                    return v["name"]
            self.n.flag("manual", f"Column {table}[{col}] was not found in the model.", f"A coluna {table}[{col}] não foi encontrada no modelo.")
            return col
        return c["name"]

    def ctype(self, node):
        if node[0] == "paren":
            return self.ctype(node[1])
        if node[0] == "col":
            c = self.columns.get((node[1], node[2]))
            return c["type"] if c else "real"
        if node[0] == "str":
            return "string"
        if node[0] == "call" and node[1] in ("FORMAT", "LEFT", "RIGHT", "MID", "UPPER", "LOWER", "TRIM", "SUBSTITUTE", "CONCATENATE", "REPT"):
            return "string"
        if node[0] == "bin" and node[1] == "&":
            return "string"
        return "real"

    def run(self, node):
        return self.x(node, False)

    def x(self, node, in_agg):
        k = node[0]
        if k == "paren":
            return "(" + self.x(node[1], in_agg) + ")"
        if k == "num":
            return node[1]
        if k == "str":
            return q_tab_str(node[1])
        if k == "bool":
            return "TRUE" if node[1] else "FALSE"
        if k == "null":
            return "NULL"
        if k == "col":
            return q_tab_field(self.colname(node[1], node[2]))
        if k == "meas":
            if node[1] in self.measures:
                return q_tab_field(self.measures[node[1]])
            # a bare [Col] inside a calculated column refers to a column of the same table
            if (self.home, node[1]) in self.columns:
                return q_tab_field(self.columns[(self.home, node[1])]["name"])
            self.n.flag("manual", f"[{node[1]}] was not found in the model.", f"[{node[1]}] não foi encontrado no modelo.")
            return q_tab_field(node[1])
        if k == "id":
            if node[1] in self.vars:
                return "(" + self.vars[node[1]] + ")"
            self.n.flag("manual", f"{node[1]} is a table or an unknown name; Tableau calculations cannot take a table.",
                        f"{node[1]} é uma tabela ou um nome desconhecido; cálculos do Tableau não recebem tabelas.")
            return "NULL"
        if k == "table":
            self.n.flag("manual", f"Table '{node[1]}' used as a value has no Tableau equivalent.", f"A tabela '{node[1]}' usada como valor não tem equivalente no Tableau.")
            return "NULL"
        if k == "var":
            for name, e in node[1]:
                self.vars[name] = self.x(e, in_agg)
            return self.x(node[2], in_agg)
        if k == "un":
            if node[1] == "NOT":
                return f"NOT ({self.x(node[2], in_agg)})"
            return f"-{self.x(node[2], in_agg)}"
        if k == "set":
            return ", ".join(self.x(i, in_agg) for i in node[1])
        if k == "bin":
            op, l, r = node[1], node[2], node[3]
            if op == "&":
                a = self.x(l, in_agg)
                b = self.x(r, in_agg)
                if self.ctype(l) != "string":
                    a = f"STR({a})"
                if self.ctype(r) != "string":
                    b = f"STR({b})"
                return f"{a} + {b}"
            if op == "&&":
                return f"({self.x(l, in_agg)} AND {self.x(r, in_agg)})"
            if op == "||":
                return f"({self.x(l, in_agg)} OR {self.x(r, in_agg)})"
            if op == "IN":
                items = r[1] if r[0] == "set" else [r]
                left = self.x(l, in_agg)
                return "(" + " OR ".join(f"{left} = {self.x(i, in_agg)}" for i in items) + ")"
            if op == "^":
                return f"POWER({self.x(l, in_agg)}, {self.x(r, in_agg)})"
            if op == "/":
                self.n.flag("review", "DAX / returns infinity on division by zero; Tableau returns NULL. Same numbers everywhere else.",
                            "O / do DAX dá infinito na divisão por zero; o Tableau dá NULL. Os demais números são iguais.")
            if op == "=" and (l[0] == "null" or r[0] == "null"):
                other = l if r[0] == "null" else r
                return f"ISNULL({self.x(other, in_agg)})"
            return f"{self.x(l, in_agg)} {op} {self.x(r, in_agg)}"
        if k == "call":
            return self.call(node, in_agg)
        raise FormulaError("cannot translate " + k)

    def table_of(self, node):
        if node[0] == "id":
            return node[1]
        if node[0] == "table":
            return node[1]
        return None

    def call(self, node, in_agg):
        name, args = node[1], node[2]
        n = len(args)
        X = lambda i: self.x(args[i], in_agg)
        plain = {"SUM": "SUM", "AVERAGE": "AVG", "MIN": "MIN", "MAX": "MAX", "MEDIAN": "MEDIAN", "COUNT": "COUNT",
                 "COUNTA": "COUNT", "DISTINCTCOUNT": "COUNTD", "STDEV.S": "STDEV", "STDEV.P": "STDEVP", "VAR.S": "VAR", "VAR.P": "VARP"}
        if name in plain and n == 1:
            return f"{plain[name]}({X(0)})"
        if name in ("MIN", "MAX") and n == 2:
            return f"{name}({X(0)}, {X(1)})"
        if name == "DISTINCTCOUNTNOBLANK" and n == 1:
            return f"COUNTD({X(0)})"
        iters = {"SUMX": "SUM", "AVERAGEX": "AVG", "MINX": "MIN", "MAXX": "MAX", "COUNTX": "COUNT", "MEDIANX": "MEDIAN",
                 "STDEVX.S": "STDEV", "STDEVX.P": "STDEVP", "VARX.S": "VAR", "VARX.P": "VARP"}
        if name in iters and n == 2:
            t = self.table_of(args[0])
            if t is not None and (t == self.home or any(tt == t for (tt, _c) in self.columns)):
                # iterating a base table row by row is what a Tableau aggregate of a row-level expression does
                return f"{iters[name]}({self.x(args[1], True)})"
            if args[0][0] == "call" and args[0][1] in ("VALUES", "DISTINCT") and args[0][2] and args[0][2][0][0] == "col":
                dim = args[0][2][0]
                inner = self.x(args[1], True)
                self.n.flag("review", f"{name} over VALUES became {{INCLUDE}}: it matches when the view does not already show that column.",
                            f"{name} sobre VALUES virou {{INCLUDE}}: bate quando a visualização ainda não mostra essa coluna.")
                return f"{iters[name]}({{INCLUDE {q_tab_field(self.colname(dim[1], dim[2]))} : {inner}}})"
            self.n.flag("manual", f"{name} over a computed table has no direct Tableau equivalent.", f"{name} sobre uma tabela calculada não tem equivalente direto no Tableau.")
            return "NULL"
        if name == "COUNTROWS" and n == 1:
            t = self.table_of(args[0])
            if t is not None:
                self.helpers.append(t)
                return f"SUM({q_tab_field('Rows (' + t + ')')})"
            if args[0][0] == "call" and args[0][1] in ("VALUES", "DISTINCT") and args[0][2] and args[0][2][0][0] == "col":
                c = args[0][2][0]
                self.n.flag("review", "COUNTROWS(VALUES(...)) became COUNTD, which does not count the blank value.",
                            "COUNTROWS(VALUES(...)) virou COUNTD, que não conta o valor em branco.")
                return f"COUNTD({q_tab_field(self.colname(c[1], c[2]))})"
            if args[0][0] == "call" and args[0][1] == "FILTER" and len(args[0][2]) == 2 and self.table_of(args[0][2][0]):
                t = self.table_of(args[0][2][0])
                self.helpers.append(t)
                cond = self.x(args[0][2][1], True)
                return f"SUM(IF {cond} THEN {q_tab_field('Rows (' + t + ')')} END)"
            self.n.flag("manual", "COUNTROWS over a computed table has no direct Tableau equivalent.", "COUNTROWS sobre uma tabela calculada não tem equivalente direto no Tableau.")
            return "NULL"
        if name == "DIVIDE":
            a, b = X(0), X(1)
            if n == 3:
                return f"IFNULL(({a}) / ({b}), {X(2)})"
            return f"({a}) / ({b})"
        if name == "IF":
            if n == 2:
                return f"IF {X(0)} THEN {X(1)} END"
            return f"IF {X(0)} THEN {X(1)} ELSE {X(2)} END"
        if name == "IF.EAGER":
            return f"IF {X(0)} THEN {X(1)} ELSE {X(2)} END" if n == 3 else f"IF {X(0)} THEN {X(1)} END"
        if name == "SWITCH" and n >= 3:
            subj = args[0]
            pairs = args[1:]
            other = None
            if len(pairs) % 2 == 1:
                other = pairs[-1]
                pairs = pairs[:-1]
            if subj[0] == "bool" and subj[1]:
                s = "IF " + " ELSEIF ".join(f"{self.x(pairs[i], in_agg)} THEN {self.x(pairs[i + 1], in_agg)}" for i in range(0, len(pairs), 2))
            else:
                s = f"CASE {self.x(subj, in_agg)} " + " ".join(f"WHEN {self.x(pairs[i], in_agg)} THEN {self.x(pairs[i + 1], in_agg)}" for i in range(0, len(pairs), 2))
            return s + (f" ELSE {self.x(other, in_agg)}" if other is not None else "") + " END"
        if name == "COALESCE" and n >= 2:
            s = X(n - 1)
            for i in range(n - 2, -1, -1):
                s = f"IFNULL({X(i)}, {s})"
            return s
        if name == "ISBLANK":
            return f"ISNULL({X(0)})"
        if name == "NOT":
            return f"NOT ({X(0)})"
        if name == "AND" and n == 2:
            return f"({X(0)} AND {X(1)})"
        if name == "OR" and n == 2:
            return f"({X(0)} OR {X(1)})"
        if name == "RELATED":
            self.n.flag("review", "RELATED became a plain field: Tableau reaches the other table through the relationship in the data source.",
                        "O RELATED virou um campo simples: o Tableau chega à outra tabela pela relação na fonte de dados.")
            return X(0)
        if name == "CALCULATE" and n >= 1:
            return self.calculate(args, in_agg)
        if name in ("TOTALYTD", "TOTALQTD", "TOTALMTD") and n == 2:
            ti = self.time_intel(("call", "DATES" + name[5:], [args[1]]), args[0], in_agg, label=name)
            if ti is not None:
                return ti
        if name in self.TIME_INTEL:
            self.n.flag("manual", f"{name} is time intelligence. In Tableau use a date filter, a table calculation such as LOOKUP(..., -1) or a relative date calculation.",
                        f"{name} é inteligência de tempo. No Tableau use filtro de data, um cálculo de tabela como LOOKUP(..., -1) ou um cálculo de data relativa.")
            return "NULL"
        if name in ("USERPRINCIPALNAME", "USERNAME") and n == 0:
            self.n.flag("review", f"{name}() became USERNAME(), the Tableau user name. Power BI gives the sign-in e-mail: check that the values you compare it with match. "
                                  "Row-level security roles become user filters on the data source.",
                        f"{name}() virou USERNAME(), o nome de usuário do Tableau. O Power BI dá o e-mail de login: confira se os valores comparados batem. "
                        "Papéis de segurança por linha viram filtros de usuário na fonte de dados.")
            return "USERNAME()"
        if name in self.FILTER_FNS:
            self.n.flag("manual", f"{name} works on the filter context, which Tableau does not have. Rebuild it with a LOD expression or a filter.",
                        f"{name} trabalha no contexto de filtro, que o Tableau não tem. Refaça com uma expressão LOD ou um filtro.")
            return "NULL"
        simple = {"ABS": "ABS", "ROUND": "ROUND", "SQRT": "SQRT", "EXP": "EXP", "LN": "LN", "SIGN": "SIGN", "POWER": "POWER",
                  "UPPER": "UPPER", "LOWER": "LOWER", "TRIM": "TRIM", "LEN": "LEN", "LEFT": "LEFT", "RIGHT": "RIGHT",
                  "MID": "MID", "YEAR": "YEAR", "MONTH": "MONTH", "DAY": "DAY", "TODAY": "TODAY", "NOW": "NOW",
                  "PI": "PI", "SIN": "SIN", "COS": "COS", "TAN": "TAN", "DEGREES": "DEGREES", "RADIANS": "RADIANS",
                  "LOG10": "LOG", "QUOTIENT": "DIV", "TRUNC": "INT", "UNICHAR": "CHAR", "UNICODE": "ASCII"}
        if name in simple:
            if name == "TRUNC" and n == 2:
                return f"ROUND({X(0)} - (0.5 * SIGN({X(0)}) / POWER(10, {X(1)})), {X(1)})"
            return f"{simple[name]}(" + ", ".join(X(i) for i in range(n)) + ")"
        if name == "INT":
            return f"FLOOR({X(0)})"
        if name == "ROUNDDOWN":
            if n == 2 and args[1] == ("num", "0"):
                return f"INT({X(0)})"
            return f"INT({X(0)} * POWER(10, {X(1)})) / POWER(10, {X(1)})"
        if name == "ROUNDUP":
            self.n.flag("review", "ROUNDUP was rebuilt with CEILING for positive numbers.", "O ROUNDUP foi refeito com CEILING para números positivos.")
            return f"CEILING({X(0)} * POWER(10, {X(1)})) / POWER(10, {X(1)})" if n == 2 else f"CEILING({X(0)})"
        if name == "CEILING":
            return f"CEILING({X(0)} / {X(1)}) * {X(1)}" if n == 2 else f"CEILING({X(0)})"
        if name == "FLOOR":
            return f"FLOOR({X(0)} / {X(1)}) * {X(1)}" if n == 2 else f"FLOOR({X(0)})"
        if name == "MOD":
            self.n.flag("review", "DAX MOD keeps the sign of the divisor; Tableau % keeps the sign of the dividend. Same result for positive numbers.",
                        "O MOD do DAX mantém o sinal do divisor; o % do Tableau mantém o do dividendo. Mesmo resultado para números positivos.")
            return f"{X(0)} % {X(1)}"
        if name == "LOG":
            return f"LOG({X(0)}, {X(1)})" if n == 2 else f"LOG({X(0)})"
        if name == "QUARTER":
            return f"DATEPART('quarter', {X(0)})"
        if name == "WEEKDAY":
            if n == 1 or (n == 2 and args[1] == ("num", "1")):
                return f"DATEPART('weekday', {X(0)})"
            self.n.flag("review", "WEEKDAY with a week start other than Sunday: check the Tableau week start.", "WEEKDAY com início de semana diferente de domingo: confira o início da semana no Tableau.")
            return f"DATEPART('weekday', {X(0)})"
        if name == "WEEKNUM":
            return f"DATEPART('week', {X(0)})"
        if name == "HOUR" or name == "MINUTE" or name == "SECOND":
            return f"DATEPART('{name.lower()}', {X(0)})"
        if name == "DATE" and n == 3:
            return f"MAKEDATE({X(0)}, {X(1)}, {X(2)})"
        if name == "DATEVALUE":
            return f"DATE({X(0)})"
        if name == "VALUE":
            return f"FLOAT({X(0)})"
        if name == "DATEDIFF" and n == 3 and args[2][0] == "id":
            return f"DATEDIFF('{args[2][1].lower()}', {X(0)}, {X(1)})"
        if name == "EDATE":
            return f"DATEADD('month', {X(1)}, {X(0)})"
        if name == "EOMONTH":
            return f"DATEADD('day', -1, DATEADD('month', {X(1)} + 1, DATETRUNC('month', {X(0)})))"
        if name == "SUBSTITUTE":
            return f"REPLACE({X(0)}, {X(1)}, {X(2)})"
        if name in ("FIND", "SEARCH"):
            if name == "SEARCH":
                self.n.flag("review", "SEARCH ignores case; Tableau FIND does not. Wrapped in LOWER on both sides.", "O SEARCH ignora maiúsculas; o FIND do Tableau não. Coloquei LOWER nos dois lados.")
                return f"FIND(LOWER({X(1)}), LOWER({X(0)}))"
            if n < 4:
                self.n.flag("review", "DAX FIND raises an error when the text is missing; Tableau returns 0.", "O FIND do DAX dá erro quando o texto não existe; o do Tableau devolve 0.")
            return f"FIND({X(1)}, {X(0)})"
        if name == "CONTAINSSTRING":
            self.n.flag("review", "CONTAINSSTRING ignores case; CONTAINS in Tableau does not. Wrapped in LOWER.", "O CONTAINSSTRING ignora maiúsculas; o CONTAINS do Tableau não. Coloquei LOWER.")
            return f"CONTAINS(LOWER({X(0)}), LOWER({X(1)}))"
        if name == "CONTAINSSTRINGEXACT":
            return f"CONTAINS({X(0)}, {X(1)})"
        if name == "CONCATENATE":
            return f"STR({X(0)}) + STR({X(1)})"
        if name == "REPT":
            self.n.flag("review", "REPT has no Tableau function; SPACE was used only when the text is a space.", "O REPT não tem função no Tableau; usei SPACE só quando o texto é um espaço.")
            return f"SPACE({X(1)})"
        if name == "FORMAT":
            self.n.flag("review", "FORMAT became STR: set the number format on the field in Tableau.", "O FORMAT virou STR: defina o formato do número no campo, no Tableau.")
            return f"STR({X(0)})"
        if name in ("BLANK",):
            return "NULL"
        if name == "ISERROR" or name == "IFERROR":
            self.n.flag("review", f"{name}: Tableau has no errors at run time, so the fallback value is used only for NULL.", f"{name}: o Tableau não tem erros em tempo de execução, então o valor alternativo vale só para NULL.")
            return f"IFNULL({X(0)}, {X(1)})" if name == "IFERROR" else "FALSE"
        if name == "SELECTEDVALUE":
            self.n.flag("review", "SELECTEDVALUE became ATTR, which shows * instead of blank when there are many values.", "O SELECTEDVALUE virou ATTR, que mostra * em vez de vazio quando há vários valores.")
            return f"ATTR({X(0)})"
        self.n.flag("manual", f"No Tableau translation for {name}().", f"Sem tradução para o Tableau de {name}().")
        return "NULL"

    def time_intel(self, fn, expr, in_agg, label=None):
        """CALCULATE(expr, <time function>) and TOTALxTD -> a Tableau table calculation, or None."""
        name, a = fn[1], fn[2]
        shown = label or name
        unit = lambda node: node[1].upper() if node and node[0] == "id" else None

        def lit(node):
            if node[0] == "num" and "." not in node[1]:
                return int(node[1])
            if node[0] == "un" and node[1] == "-" and node[2][0] == "num":
                return -int(node[2][1])
            return None
        e = self.x(expr, in_agg)
        additive = expr[0] == "call" and expr[1] in ("SUM", "COUNT", "COUNTA", "COUNTROWS", "COUNTX", "SUMX")
        if name in ("DATESYTD", "DATESQTD", "DATESMTD"):
            period = {"DATESYTD": ("year", "ano"), "DATESQTD": ("quarter", "trimestre"), "DATESMTD": ("month", "mês")}[name]
            if not additive and expr[0] != "meas":
                return None
            self.n.flag("review", f"{shown} became RUNNING_SUM: set Compute Using to the date and restart every {period[0]}. "
                                  "It is right for sums and counts only.",
                        f"{shown} virou RUNNING_SUM: em Calcular usando, escolha a data e reinicie a cada {period[1]}. "
                        "Só está certo para somas e contagens.")
            return f"RUNNING_SUM({e})"
        if name in ("SAMEPERIODLASTYEAR", "PREVIOUSYEAR", "PREVIOUSQUARTER", "PREVIOUSMONTH", "PREVIOUSDAY"):
            per = {"SAMEPERIODLASTYEAR": "year", "PREVIOUSYEAR": "year", "PREVIOUSQUARTER": "quarter", "PREVIOUSMONTH": "month", "PREVIOUSDAY": "day"}[name]
            k = -1
        elif name == "DATESINPERIOD" and len(a) == 4 and lit(a[2]) is not None and lit(a[2]) < 0 and unit(a[3]) and (
                additive or expr[0] == "meas") and a[1][0] == "call" and a[1][1] in ("MAX", "LASTDATE"):
            k, per = -lit(a[2]) - 1, unit(a[3]).lower()
            pt = {"year": "ano", "quarter": "trimestre", "month": "mês", "day": "dia"}.get(per, per)
            self.n.flag("review", f"DATESINPERIOD became WINDOW_SUM(..., -{k}, 0): a moving total over {k + 1} marks, right when the view shows one mark per {per} "
                                  "and for sums and counts only.",
                        f"DATESINPERIOD virou WINDOW_SUM(..., -{k}, 0): um total móvel de {k + 1} marcas, certo quando a visualização mostra uma marca por {pt} "
                        "e só para somas e contagens.")
            return f"WINDOW_SUM({e}, -{k}, 0)"
        elif name in ("DATEADD", "PARALLELPERIOD") and len(a) == 3 and lit(a[1]) is not None and unit(a[2]):
            per, k = unit(a[2]).lower(), lit(a[1])
        else:
            return None
        pt = {"year": "ano", "quarter": "trimestre", "month": "mês", "day": "dia"}.get(per, per)
        self.n.flag("review", f"{name} became LOOKUP(..., {k}): it is right when the view shows one mark per {per} along the date. "
                              f"With a finer date level, change the offset (for example -12 for months against last year).",
                    f"{name} virou LOOKUP(..., {k}): está certo quando a visualização mostra uma marca por {pt} ao longo da data. "
                    f"Com um nível de data menor, mude o deslocamento (por exemplo -12 para meses contra o ano anterior).")
        return f"LOOKUP({e}, {k})"

    def lod(self, text, in_agg):
        """A level of detail expression is a row-level value in Tableau: next to aggregates it needs an aggregate around it."""
        return text if (in_agg or self.is_column) else f"MIN({text})"

    def calculate(self, args, in_agg):
        """CALCULATE(expr, simple filters) -> the aggregate of an IF; anything that touches the filter context is manual."""
        expr = args[0]
        conds = []
        for f in args[1:]:
            if f[0] == "bin" and f[1] in ("=", "<>", "<", ">", "<=", ">=", "IN") and f[2][0] == "col":
                conds.append(self.x(f, True))
            elif f[0] == "bin" and f[1] in ("&&", "||"):
                conds.append(self.x(f, True))
            elif f[0] == "call" and f[1] in ("ALL", "REMOVEFILTERS", "ALLEXCEPT"):
                cols = [a for a in f[2] if a[0] == "col"]
                if f[1] == "ALLEXCEPT":
                    keep = ", ".join(q_tab_field(self.colname(c[1], c[2])) for c in cols)
                    self.n.flag("review", "CALCULATE with ALLEXCEPT became {FIXED} on the kept columns. FIXED also ignores the sheet filters that are not context filters.",
                                "CALCULATE com ALLEXCEPT virou {FIXED} nas colunas mantidas. O FIXED também ignora os filtros da planilha que não são de contexto.")
                    return self.lod(f"{{FIXED {keep} : {self.x(expr, True)}}}" if keep else f"{{FIXED : {self.x(expr, True)}}}", in_agg)
                if not cols:
                    self.n.flag("review", "CALCULATE(..., ALL(table)) became {FIXED : ...}, the total over all rows.",
                                "CALCULATE(..., ALL(tabela)) virou {FIXED : ...}, o total de todas as linhas.")
                    return self.lod(f"{{FIXED : {self.x(expr, True)}}}", in_agg)
                excl = ", ".join(q_tab_field(self.colname(c[1], c[2])) for c in cols)
                self.n.flag("review", "CALCULATE removing filters from columns became {EXCLUDE}: it matches when those columns are in the view.",
                            "CALCULATE removendo filtros de colunas virou {EXCLUDE}: bate quando essas colunas estão na visualização.")
                return self.lod(f"{{EXCLUDE {excl} : {self.x(expr, True)}}}", in_agg)
            else:
                inner = f[1] if f[0] == "call" else "a table expression"
                if f[0] == "call" and f[1] in self.TIME_INTEL and len(args) == 2:
                    ti = self.time_intel(f, expr, in_agg)
                    if ti is not None:
                        return ti
                if f[0] == "call" and f[1] in self.TIME_INTEL:
                    self.n.flag("manual", f"CALCULATE with {f[1]} is time intelligence. In Tableau use a date filter or a table calculation such as LOOKUP(..., -1).",
                                f"CALCULATE com {f[1]} é inteligência de tempo. No Tableau use filtro de data ou um cálculo de tabela como LOOKUP(..., -1).")
                else:
                    self.n.flag("manual", f"CALCULATE with {inner} changes the filter context; rebuild it with a LOD expression or a filter.",
                                f"CALCULATE com {inner} muda o contexto de filtro; refaça com uma expressão LOD ou um filtro.")
                return "NULL"
        if not conds:
            return self.x(expr, in_agg)
        cond = " AND ".join(conds)
        # SUM(x) filtered by c == SUM(IF c THEN x END): exact for additive aggregates and COUNTD
        if expr[0] == "call" and expr[1] in ("SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA", "DISTINCTCOUNT", "MEDIAN") and len(expr[2]) == 1:
            fn = {"SUM": "SUM", "AVERAGE": "AVG", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT", "COUNTA": "COUNT", "DISTINCTCOUNT": "COUNTD", "MEDIAN": "MEDIAN"}[expr[1]]
            self.n.flag("review", "CALCULATE with a filter became an aggregate of IF. In DAX the filter replaces a slicer on the same column; in Tableau both apply.",
                        "CALCULATE com filtro virou uma agregação de IF. No DAX o filtro substitui uma segmentação na mesma coluna; no Tableau os dois valem.")
            return f"{fn}(IF {cond} THEN {self.x(expr[2][0], True)} END)"
        if expr[0] == "call" and expr[1] in ("SUMX", "AVERAGEX") and len(expr[2]) == 2 and self.table_of(expr[2][0]):
            fn = "SUM" if expr[1] == "SUMX" else "AVG"
            self.n.flag("review", "CALCULATE with a filter became an aggregate of IF. In DAX the filter replaces a slicer on the same column; in Tableau both apply.",
                        "CALCULATE com filtro virou uma agregação de IF. No DAX o filtro substitui uma segmentação na mesma coluna; no Tableau os dois valem.")
            return f"{fn}(IF {cond} THEN {self.x(expr[2][1], True)} END)"
        if expr[0] == "call" and expr[1] == "COUNTROWS" and len(expr[2]) == 1 and self.table_of(expr[2][0]):
            t = self.table_of(expr[2][0])
            self.helpers.append(t)
            return f"SUM(IF {cond} THEN {q_tab_field('Rows (' + t + ')')} END)"
        self.n.flag("manual", "CALCULATE over a measure with a filter needs the measure rewritten with the condition inside.",
                    "CALCULATE sobre uma medida com filtro precisa da medida reescrita com a condição dentro.")
        return "NULL"


def dax_to_tableau(expr, columns, measures, home, is_column=False):
    """Returns {"formula", "level", "why", "helpers"}."""
    try:
        tree = parse_dax(expr)
    except FormulaError as e:
        return {"formula": "NULL", "level": "manual", "helpers": [],
                "why": [{"level": "manual", "en": f"Could not read the DAX ({e}).", "pt": f"Não foi possível ler o DAX ({e})."}]}
    tr = DaxToTab(columns, measures, home, is_column)
    try:
        out = tr.run(tree)
    except FormulaError as e:
        tr.n.flag("manual", f"Could not translate ({e}).", f"Não foi possível traduzir ({e}).")
        out = "NULL"
    if tr.n.level == "manual":
        return {"formula": "NULL", "draft": out, "level": "manual", "why": tr.n.why, "helpers": []}
    return {"formula": out, "level": tr.n.level, "why": tr.n.why, "helpers": sorted(set(tr.helpers))}


# ------------------------------------------------------------------ Tableau table calculations -> Power BI visual calculations
# A table calculation runs over the marks of one sheet. Power BI's visual calculations do the same over the rows of
# one visual, so the formula becomes a visual calculation on each chart that uses it. The aggregates inside it become
# ordinary model measures ("bases"), which the visual calculation reads by name.

VC_AGGX = {"SUM": "SUMX", "AVG": "AVERAGEX", "MIN": "MINX", "MAX": "MAXX", "COUNT": "COUNTX", "MEDIAN": "MEDIANX"}
VC_MANUAL = {"FIRST", "LAST", "SIZE", "PREVIOUS_VALUE", "RANK_MODIFIED", "RANK_PERCENTILE", "WINDOW_STDEV", "WINDOW_VAR",
             "WINDOW_PERCENTILE", "WINDOW_CORR", "WINDOW_COVAR", "SCRIPT_REAL", "SCRIPT_STR", "SCRIPT_INT", "SCRIPT_BOOL",
             "MODEL_EXTENSION_REAL", "MODEL_PERCENTILE", "MODEL_QUANTILE"}


def has_table_calc(node):
    return any(n[0] == "call" and n[1] in T_TABLE_CALC and n[1] != "TOTAL" for n in walk(node))


def _int_lit(node):
    if node[0] == "num" and "." not in node[1]:
        return int(node[1])
    if node[0] == "un" and node[1] == "-" and node[2][0] == "num" and "." not in node[2][1]:
        return -int(node[2][1])
    if node[0] == "paren":
        return _int_lit(node[1])
    return None


def tableau_to_visual(formula, fields, home):
    """A Tableau formula with table calculations -> {"expr", "bases": [dax], "level", "why"}, or None without one.

    In "expr", base measure i is written {{B<i>}}; the caller puts in the measure names."""
    try:
        tree = parse_tableau(formula)
    except FormulaError:
        return None
    if not has_table_calc(tree):
        return None
    n = Notes()
    bases = []
    holes = {}

    def base(node):
        tr = TabToDax(fields, home)
        try:
            dax = tr.run(node)
        except FormulaError as e:
            n.flag("manual", f"Could not translate ({e}).", f"Não foi possível traduzir ({e}).")
            dax = "BLANK()"
        if isinstance(dax, tuple):
            dax = f"SUMX(VALUES({dax[1]}), CALCULATE({dax[2]}))"
        for w in tr.n.why:
            n.flag(w["level"], w["en"], w["pt"])
        if tr.lods:
            n.flag("manual", "A FIXED expression inside a table calculation: rebuild it by hand.",
                   "Uma expressão FIXED dentro de um cálculo de tabela: refaça à mão.")
        if dax not in bases:
            bases.append(dax)
        return "{{B%d}}" % bases.index(dax)

    def vc(node):
        """Visual-calculation DAX for a node that holds a table calculation or an aggregate."""
        if not has_table_calc(node):
            if tableau_is_agg(node, lambda nm: fields.get(nm, {}).get("kind") == "aggcalc"):
                return base(node)
            return None  # constants and operators: translated with the skeleton
        if node[0] == "call" and node[1] in T_TABLE_CALC:
            return tc(node)
        return None

    def tc(node):
        name, args = node[1], node[2]
        if name in VC_MANUAL:
            n.flag("manual", f"{name} has no visual-calculation equivalent: rebuild it by hand.",
                   f"{name} não tem equivalente em cálculo visual: refaça à mão.")
            return "BLANK()"
        A = [skeleton(a) for a in args]
        if name == "INDEX":
            return "ROWNUMBER(ROWS)"
        if name == "RUNNING_SUM" and len(A) == 1:
            return f"RUNNINGSUM({A[0]})"
        if name.startswith("RUNNING_") and len(A) == 1:
            fn = VC_AGGX.get(name.split("_", 1)[1])
            if fn:
                return f"{fn}(WINDOW(1, ABS, 0, REL, ROWS), {A[0]})"
        if name.startswith("WINDOW_") and len(A) in (1, 3):
            fn = VC_AGGX.get(name.split("_", 1)[1])
            if fn:
                if len(A) == 1:
                    return f"{fn}(WINDOW(1, ABS, -1, ABS, ROWS), {A[0]})"
                a, b = _int_lit(args[1]), _int_lit(args[2])
                if a is not None and b is not None:
                    return f"{fn}(WINDOW({a}, REL, {b}, REL, ROWS), {A[0]})"
        if name == "LOOKUP" and len(A) == 2:
            k = _int_lit(args[1])
            if k == -1:
                return f"PREVIOUS({A[0]})"
            if k == 1:
                return f"NEXT({A[0]})"
            if k == 0:
                return A[0]
            if k is not None:
                return f"CALCULATE({A[0]}, OFFSET({k}, ROWS))"
        if name in ("RANK", "RANK_DENSE", "RANK_UNIQUE") and len(A) in (1, 2):
            order = "ASC" if len(args) == 2 and args[1][0] == "str" and args[1][1].lower() == "asc" else "DESC"
            if name == "RANK_UNIQUE":
                return f"ROWNUMBER(ROWS, ORDERBY({A[0]}, {order}))"
            return f"RANK({'DENSE' if name == 'RANK_DENSE' else 'SKIP'}, ROWS, ORDERBY({A[0]}, {order}))"
        n.flag("manual", f"{name} with these arguments has no visual-calculation form: rebuild it by hand.",
               f"{name} com estes argumentos não tem forma em cálculo visual: refaça à mão.")
        return "BLANK()"

    def skeleton(node):
        """Translate node: pieces with aggregates or table calculations become holes, the rest goes through TabToDax."""
        direct = vc(node)
        if direct is not None:
            return direct
        k = node[0]
        if k in ("field",):
            f = fields.get(node[1], {})
            if f.get("kind") in ("column", "rowcalc"):
                n.flag("manual", f"[{node[1]}] is read row by row inside a table calculation: rebuild it by hand.",
                       f"[{node[1]}] é lido linha a linha dentro de um cálculo de tabela: refaça à mão.")
                return "BLANK()"
        # replace every child that needs a hole with a placeholder field, translate, then fill the holes
        sub = {}

        def mark(x):
            if isinstance(x, tuple) and x and isinstance(x[0], str):
                v = vc(x)
                if v is not None:
                    key = f"zzvc{len(holes)}zz"
                    holes[key] = v
                    sub[key] = v
                    return ("field", key)
                if has_table_calc(x) or tableau_is_agg(x, lambda nm: fields.get(nm, {}).get("kind") == "aggcalc"):
                    return tuple(mark(p) for p in x) if x[0] not in ("call",) else (x[0], x[1], [mark(a) for a in x[2]])
                return x
            if isinstance(x, list):
                return [mark(y) for y in x]
            if isinstance(x, tuple):
                return tuple(mark(y) for y in x)
            return x
        marked = mark(node) if node[0] != "call" else (node[0], node[1], [mark(a) for a in node[2]])
        fx = dict(fields)
        for key in sub:
            fx[key] = {"kind": "aggcalc", "out": key, "table": home, "type": "real"}
        tr = TabToDax(fx, home)
        try:
            dax = tr.run(marked)
        except FormulaError as e:
            n.flag("manual", f"Could not translate ({e}).", f"Não foi possível traduzir ({e}).")
            return "BLANK()"
        for w in tr.n.why:
            n.flag(w["level"], w["en"], w["pt"])
        for key, v in sub.items():
            dax = dax.replace(q_dax_col(key), v)
        return dax

    expr = skeleton(tree)
    n.flag("review", "Rebuilt as a visual calculation on each chart that uses it. Tableau runs table calculations across the table by default "
                     "('Compute using'); check that the direction matches the chart.",
           "Refeito como cálculo visual em cada gráfico que o usa. O Tableau roda cálculos de tabela pela tabela por padrão "
           "('Calcular usando'); confira se a direção bate com o gráfico.")
    return {"expr": expr, "bases": bases, "level": n.level, "why": n.why}

"""Shiftproof verify: run the parity checks on both databases and say what matched.

A match is a fingerprint, not a mathematical guarantee: it compares numbers taken from the data, not every row.

Runs on the user's machine with the user's own credentials; nothing goes to Telpe. Each object gets
three kinds of checks, computed on the old engine and on the new one:
  * the fingerprint from shiftproof_checks.sql: row count, non-NULL and distinct counts per column;
  * value checks: SUM, MIN and MAX of numeric columns (this is what catches 7/2 = 3 against 3.5), MIN and MAX of
    text and date columns;
  * sample rows: when a column is unique, the rows of its first and last keys are read on both sides, column by column.
Every number must match (floating sums within a relative 1e-9). The content of text columns is never printed or
saved, only the names of the columns that differ; show=True (--show-values) prints it.

Connections are URLs. A ${NAME} inside one is read from the environment, so passwords stay out of
the shell history:
  sqlite:///file.db (relative)  sqlite:////abs/file.db   duckdb:///file.duckdb
  postgres://user:${PGPASSWORD}@host:5432/db      redshift://user:${PW}@host:5439/db
  mysql://user:${PW}@host:3306/db   mssql://user:${PW}@host:1433/db
  oracle://user:${PW}@host:1521/service
  snowflake://user:${PW}@account/database/schema?warehouse=WH&role=R   (or ?authenticator=externalbrowser)
  databricks://${DATABRICKS_TOKEN}@host/sql/1.0/warehouses/ID
  athena://eu-west-1/?s3_staging_dir=s3://bucket/path/&work_group=primary   (AWS credentials as usual)
  trino://user@host:8080/catalog/schema       presto://user@host:8080/catalog/schema
  bigquery://project                clickhouse://user:${PW}@host:8123/db
  spark://local                     (a local SparkSession; pyspark installed)
Only the driver for the URL you use has to be installed.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import hashlib
import json
import math
import os
import re
import sys
from urllib.parse import parse_qs, unquote, urlparse

import sqlglot
from sqlglot import exp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shiftproof  # noqa: E402

DRIVERS = {
    "sqlite": "(built in)", "duckdb": "pip install duckdb", "postgres": "pip install psycopg[binary]",
    "postgresql": "pip install psycopg[binary]", "redshift": "pip install psycopg[binary]", "mysql": "pip install pymysql",
    "mssql": "pip install pymssql", "oracle": "pip install oracledb", "snowflake": "pip install snowflake-connector-python",
    "databricks": "pip install databricks-sql-connector", "athena": "pip install pyathena",
    "trino": "pip install trino", "presto": "pip install trino", "bigquery": "pip install google-cloud-bigquery",
    "clickhouse": "pip install clickhouse-connect", "spark": "pip install pyspark",
}


class VerifyError(Exception):
    pass


def _env(s):
    def sub(m):
        if m.group(1) not in os.environ:
            raise VerifyError(f"environment variable {m.group(1)} is not set")
        return os.environ[m.group(1)]
    return re.sub(r"\$\{(\w+)\}", sub, s)


def _need(module, scheme):
    try:
        return __import__(module, fromlist=["_"])
    except ImportError:
        raise VerifyError(f"the {scheme}:// driver is not installed: {DRIVERS.get(scheme, '')}") from None


class _SparkConn:
    """A small DB-API look-alike over a SparkSession, so spark://local works like the others."""
    def __init__(self, warehouse=None):
        pyspark = _need("pyspark.sql", "spark")
        import tempfile
        # tables written by copy go to a scratch folder unless spark://local?warehouse=/path says otherwise
        self.s = (pyspark.SparkSession.builder.appName("shiftproof").master("local[*]")
                  .config("spark.ui.enabled", "false")
                  .config("spark.sql.warehouse.dir", warehouse or tempfile.mkdtemp(prefix="shiftproof-spark-"))
                  .getOrCreate())

    def cursor(self):
        conn = self

        class C:
            description, rows = None, []

            def execute(self, sql):
                df = conn.s.sql(sql)
                self.description = [(f, None) for f in df.columns]
                self.rows = [tuple(r) for r in df.collect()]

            def fetchall(self):
                out, self.rows = self.rows, []
                return out

            def fetchmany(self, n):
                out, self.rows = self.rows[:n], self.rows[n:]
                return out

            def close(self):
                pass
        return C()

    def commit(self):
        pass

    def close(self):
        pass


_SECRETS = set()  # the parts of every connection URL of this run


def why(e, limit=300):
    """An error's first line as it can be printed: drivers like to quote the host, the password or the whole URL."""
    text = re.sub(r"\b[a-z][a-z0-9+]*://\S+", "***", (str(e).splitlines() or [type(e).__name__])[0], flags=re.I)
    for s in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(s, "***")
    return text[:limit]


def connect(url, write=False):
    """A DB-API connection for a URL (see the module help). Read only unless write (the copy's target)."""
    try:
        u = urlparse(url)
        u.port
    except ValueError:  # its message quotes a piece of the password
        raise VerifyError("the connection URL could not be read: write special characters in the password with %, for example %2F for /") from None
    _SECRETS.update(x for y in (url, u.netloc, u.hostname, u.password, u.username if u.scheme == "databricks" else "", *parse_qs(u.query).get("password", []))
                    if y for x in (y, unquote(_env(y))) if len(x) > 2)
    scheme = u.scheme.lower()
    q = {k: v[-1] for k, v in parse_qs(u.query).items()}
    user, pw = unquote(_env(u.username or "")), unquote(_env(u.password or ""))
    host, port = u.hostname or "", u.port
    path = unquote(u.path or "")
    parts = [p for p in path.split("/") if p]
    # file databases: sqlite:///relative.db and sqlite:////absolute/path.db, as in SQLAlchemy
    fpath = path[1:] if path.startswith("/") else path
    if scheme in ("sqlite", "duckdb") and not write and not os.path.isfile(fpath):
        raise VerifyError(f"no database file at {fpath or '(empty path)'}")
    if scheme == "sqlite":
        import sqlite3
        if write:
            return sqlite3.connect(fpath)
        return sqlite3.connect(f"file:{fpath}?mode=ro", uri=True)   # read only: verify never changes data
    if scheme == "duckdb":
        return _need("duckdb", scheme).connect(fpath, read_only=not write)
    if scheme in ("postgres", "postgresql", "redshift"):
        try:
            pg = __import__("psycopg")
        except ImportError:
            pg = _need("psycopg2", scheme)
        return pg.connect(host=host, port=port or (5439 if scheme == "redshift" else 5432), user=user, password=pw,
                          dbname=parts[0] if parts else None, **q)
    if scheme == "mysql":
        return _need("pymysql", scheme).connect(host=host, port=port or 3306, user=user, password=pw,
                                                database=parts[0] if parts else None)
    if scheme == "mssql":
        return _need("pymssql", scheme).connect(server=host, port=port or 1433, user=user, password=pw,
                                                database=parts[0] if parts else None)
    if scheme == "oracle":
        return _need("oracledb", scheme).connect(user=user, password=pw, dsn=f"{host}:{port or 1521}/{parts[0] if parts else ''}")
    if scheme == "snowflake":
        kw = dict(user=user, account=host, **q)
        if pw:
            kw["password"] = pw
        if parts:
            kw["database"] = parts[0]
        if len(parts) > 1:
            kw["schema"] = parts[1]
        return _need("snowflake.connector", scheme).connect(**kw)
    if scheme == "databricks":
        return _need("databricks.sql", scheme).connect(server_hostname=host, http_path="/" + "/".join(parts),
                                                       access_token=user or os.environ.get("DATABRICKS_TOKEN", ""))
    if scheme == "athena":
        return _need("pyathena", scheme).connect(region_name=host, **q)
    if scheme in ("trino", "presto"):
        tr = _need("trino.dbapi", scheme)
        auth = None
        if pw:
            auth = _need("trino.auth", scheme).BasicAuthentication(user, pw)
        return tr.connect(host=host, port=port or 8080, user=user or "shiftproof", catalog=parts[0] if parts else None,
                          schema=parts[1] if len(parts) > 1 else None, auth=auth,
                          http_scheme="https" if pw or q.get("https") else "http")
    if scheme == "bigquery":
        bq = _need("google.cloud.bigquery", scheme)
        from google.cloud.bigquery import dbapi
        return dbapi.connect(bq.Client(project=host or None))
    if scheme == "clickhouse":
        cc = _need("clickhouse_connect.dbapi", scheme)
        return cc.connect(host=host, port=port or 8123, username=user or "default", password=pw,
                          database=parts[0] if parts else "default")
    if scheme == "spark":
        return _SparkConn(q.get("warehouse"))
    raise VerifyError(f"unknown connection type {scheme}:// (known: {', '.join(sorted(DRIVERS))})")


def redact(url):
    """The URL as it can be printed: no password, no token."""
    u = urlparse(url)
    netloc = u.hostname or ""
    if u.username and not u.password and u.scheme == "databricks":
        netloc = "***@" + netloc
    elif u.username:
        netloc = f"{u.username}{':***' if u.password else ''}@{netloc}"
    if u.port:
        netloc += f":{u.port}"
    return f"{u.scheme}://{netloc}{u.path}"


# ---------------------------------------------------------------- the checks

def parse_checks(text):
    """shiftproof_checks.sql -> [{name, source_sql, target_sql}] (each block has the old engine first)."""
    out = []
    for block in re.split(r"^-- ==== ", text, flags=re.M)[1:]:
        name = block.split("\n", 1)[0].split("  (")[0].strip()
        cut = re.search(r"^-- not compared: (.*)$", block, flags=re.M)
        qs = [q.strip() for q in re.split(r"^-- on [^\n]*:\s*$", block, flags=re.M)[1:]]
        qs = [re.sub(r";\s*$", "", q.split("\n-- ")[0].strip()) for q in qs]
        if len(qs) == 2 and all(qs):
            out.append({"name": name, "source_sql": qs[0], "target_sql": qs[1], "not_compared": cut.group(1).split(", ") if cut else []})
    return out


def _rows(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        cols = [d[0].lower() for d in cur.description]
        return cols, cur.fetchall()
    except Exception:
        try:
            conn.rollback()  # PostgreSQL refuses everything after an error until this
        except Exception:
            pass
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _one(conn, sql):
    cols, rows = _rows(conn, sql)
    return dict(zip(cols, rows[0])) if rows else {}


def _num(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float, decimal.Decimal)):
        return v
    try:
        return decimal.Decimal(str(v))
    except Exception:
        return v


def _day(v):
    """Dates and times in one form on every engine: a midnight is its day, and text that is a date reads as one."""
    if isinstance(v, str) and re.match(r"\d{4}-\d\d-\d\d", v):
        try:
            v = _dt.datetime.fromisoformat(v)
        except ValueError:
            return v
    if isinstance(v, _dt.datetime):
        return v.date().isoformat() if v.time() == _dt.time(0) else v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", "replace")
    return v.isoformat() if isinstance(v, _dt.date) else v


def same(a, b, rel=1e-9):
    a, b = _num(_day(a)), _num(_day(b))
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float, decimal.Decimal)) and isinstance(b, (int, float, decimal.Decimal)):
        fa, fb = float(a), float(b)
        if math.isnan(fa) or math.isnan(fb):
            return math.isnan(fa) and math.isnan(fb)
        return fa == fb or abs(fa - fb) <= rel * max(abs(fa), abs(fb), 1.0)
    return str(a) == str(b)


def _from(sql, dialect):
    """The FROM of a fingerprint query, to point new aggregates at the same object."""
    tree = sqlglot.parse_one(sql, read=dialect)
    return tree.args.get("from_") or tree.args.get("from")


def _bytes_order(col, dialect):
    """Text compared byte by byte, so that the first and the last value do not depend on each engine's collation."""
    if dialect == "postgres":
        return exp.Collate(this=col, expression=exp.to_identifier("C", quoted=True))
    if dialect == "tsql":
        return exp.Collate(this=col, expression=exp.var("Latin1_General_BIN2"))
    return exp.cast(col, "BINARY") if dialect == "mysql" else col


def _values_query(fp_sql, dialect, cols):
    """SUM (numbers), MIN and MAX of the columns [(name, kind)], over the same FROM as the fingerprint."""
    proj = []
    for i, (c, kind) in enumerate(cols):
        col = exp.column(c, quoted=True)
        if kind == "number":
            proj.append(exp.alias_(exp.Sum(this=exp.cast(col.copy(), "DOUBLE")), f"v{i}__sum"))
        by = _bytes_order(col, dialect) if kind == "text" else col
        proj += [exp.alias_(exp.Min(this=by.copy()), f"v{i}__min"), exp.alias_(exp.Max(this=by.copy()), f"v{i}__max")]
    return exp.select(*proj).from_(_from(fp_sql, dialect).this.copy()).sql(dialect)


def _sample_query(fp_sql, dialect, cols, limit=50, order=None, desc=False, keys=None):
    q = exp.select(*(exp.column(c, quoted=True) for c in cols)).from_(_from(fp_sql, dialect).this.copy())
    if order:
        q = q.order_by(exp.Ordered(this=exp.column(order, quoted=True), desc=desc))
    if keys is not None:
        return q.where(exp.column(cols[0], quoted=True).isin(*(exp.convert(k) for k in keys))).sql(dialect)
    return q.limit(limit).sql(dialect)


def _kind(values):
    """number, date or text, judged by the values the old engine returns; None when there is nothing to judge by."""
    vals = [v for v in values if v is not None]
    if not vals or any(isinstance(v, bool) for v in vals):
        return None
    for kind, types in (("number", (int, float, decimal.Decimal)), ("date", (_dt.date, _dt.datetime)), ("text", (str,))):
        if all(isinstance(v, types) for v in vals):
            return kind
    return None


def _kinds(old, new):
    """[(column, kind on the old engine, kind on the new one)] that can be compared: a date kept as text is still a date."""
    out = []
    for i in range(len(old[0]) if old else 0):
        x, y = _kind([r[i] for r in old]), _kind([r[i] for r in new])
        if x and y and (x == y or "number" not in (x, y)):
            out.append((i, x, y))
    return out


def _sample_rows(pair, src, dst, src_dialect, dst_dialect, scols, cols, fp, rows, show):
    """The rows of the first and last keys on both sides: {key, rows, different: [{key, columns}]}; None without a unique column."""
    def unique(c):
        safe = re.sub(r"\W+", "_", c).strip("_").lower() or "col"
        return fp.get("row_count") and fp.get(f"{safe}__non_null") == fp.get(f"{safe}__distinct") == fp["row_count"]
    at = next((i for i, c in enumerate(scols) if unique(c)), None)
    if at is None:
        return None
    pick = lambda cs: [cs[at]] + [c for i, c in enumerate(cs) if i != at]  # noqa: E731  the key goes first
    old = {}
    for desc in (False, True):
        for r in _rows(src, _sample_query(pair["source_sql"], src_dialect, pick(scols), limit=rows, order=scols[at], desc=desc))[1]:
            old[r[0]] = r
    if any(isinstance(k, float) for k in old):
        return None
    new = {str(_num(_day(r[0]))): r for r in _rows(dst, _sample_query(pair["target_sql"], dst_dialect, pick(cols), keys=list(old)))[1]}
    names, bad = [c.lower() for c in pick(scols)], []
    for k, r in old.items():
        other = new.get(str(_num(_day(k))))
        diff = ["(row missing)"] if other is None else [n for n, a, b in zip(names, r, other) if not same(a, b)]
        if diff:
            bad.append({"key": _show(k, show), "columns": diff})
    return {"key": names[0], "rows": len(old), "different": bad}


def _show(v, show):
    """Text out of the user's tables stays out of logs and reports unless they ask for it."""
    return "(text)" if isinstance(v, (str, bytes, bytearray)) and not show and not re.fullmatch(r"[\d\s:.T+-]*", str(_day(v))) else _plain(_day(v))


def _fp_columns(name, sql, dialect):
    """The column names behind a fingerprint, from its non_null aliases."""
    cols = []
    for e in sqlglot.parse_one(sql, read=dialect).expressions:
        if e.alias.endswith("__non_null") and isinstance(e.this, exp.Count) and isinstance(e.this.this, exp.Column):
            cols.append(e.this.this.name)
    return cols


def check_one(pair, src, dst, src_dialect, dst_dialect, values=True, rows=20, show=False):
    """One object on both engines -> {name, status, rows, checks: [{metric, source, target, ok}], error, not_compared, sample}."""
    res = {"name": pair["name"], "status": "matched", "checks": [], "error": None, "not_compared": pair.get("not_compared") or []}
    try:
        a = _one(src, pair["source_sql"])
    except Exception as e:
        return dict(res, status="failed", error=f"source: {why(e)}")
    try:
        b = _one(dst, pair["target_sql"])
    except Exception as e:
        return dict(res, status="failed", error=f"target: {why(e)}")

    def add(metric, x, y):
        res["checks"].append({"metric": metric, "source": _show(x, show), "target": _show(y, show), "ok": same(x, y)})
    for k in a:
        add(k, a[k], b.get(k))
    res["rows"] = _plain(a.get("row_count"))
    cols = _fp_columns(pair["name"], pair["target_sql"], dst_dialect)
    scols = _fp_columns(pair["name"], pair["source_sql"], src_dialect)
    res["columns"] = len(scols)
    if values and scols and len(cols) == len(scols):
        try:
            kinds = _kinds(_rows(src, _sample_query(pair["source_sql"], src_dialect, scols))[1], _rows(dst, _sample_query(pair["target_sql"], dst_dialect, cols))[1])
            if kinds:
                va = _one(src, _values_query(pair["source_sql"], src_dialect, [(scols[i], x) for i, x, _ in kinds]))
                vb = _one(dst, _values_query(pair["target_sql"], dst_dialect, [(cols[i], y) for i, _, y in kinds]))
                for j, (i, kind, _) in enumerate(kinds):
                    for m in ("sum", "min", "max") if kind == "number" else ("min", "max"):
                        add(f"{scols[i].lower()}__{m}", va.get(f"v{j}__{m}"), vb.get(f"v{j}__{m}"))
        except Exception as e:  # value checks are a bonus: the fingerprint still stands
            res["values_error"] = why(e, 200)
        if rows:
            try:
                res["sample"] = _sample_rows(pair, src, dst, src_dialect, dst_dialect, scols, cols, a, rows, show)
            except Exception as e:
                res["sample_error"] = why(e, 200)
            if res.get("sample"):
                n, bad = res["sample"]["rows"], len(res["sample"]["different"])
                res["checks"].append({"metric": "sample_rows", "source": n, "target": n - bad, "ok": not bad})
    if not all(c["ok"] for c in res["checks"]):
        res["status"] = "mismatched"
    return res


def _plain(v):
    if isinstance(v, decimal.Decimal):
        return float(v) if v != v.to_integral_value() else int(v)
    if isinstance(v, (_dt.date, _dt.datetime)):
        return v.isoformat()
    return v


def fingerprint_hash(res):
    """What matched, as a short hash: the baseline remembers it so a later run can tell if anything moved."""
    body = json.dumps([[c["metric"], c["target"]] for c in res["checks"]], sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def verify(pairs, src, dst, src_dialect, dst_dialect, values=True, progress=None, rows=20, show=False):
    out = []
    for p in pairs:
        r = check_one(p, src, dst, src_dialect, dst_dialect, values, rows, show)
        if r["status"] == "matched":
            r["hash"] = fingerprint_hash(r)
        out.append(r)
        if progress:
            progress(r)
    return out


WORDS = {
    "en": {"head": "Shiftproof parity run", "matched": "matched", "mismatched": "DIFFERENT", "failed": "could not run",
           "sum": "{m} of {n} objects matched on both engines · {d} different · {f} could not run",
           "obj": "Object", "st": "Result", "rows": "Rows", "diff": "What differs", "metric": "Number",
           "src": "Old engine", "dst": "New engine", "none": "Nothing to compare: no parity blocks found.",
           "values": "value checks skipped: {e}", "rowsfail": "sample rows skipped: {e}",
           "print": "A match is a fingerprint: counts, sums, first and last values and a sample of rows are equal. It does not compare every row.",
           "cut": "only {n} of {t} columns were compared. Left out: {c}", "star": "only the row count was compared (SELECT * or no named columns)",
           "nokey": "no column is unique, so no rows were compared one by one", "key": "Key `{k}`", "cols": "Columns that differ",
           "free": "**{n} more object(s) not compared** ({names}): the free version compares 3 per run. "
                   "Set `SHIFTPROOF_LICENSE` to your Shiftproof Pro key to compare all of them."},
    "pt": {"head": "Paridade do Shiftproof", "matched": "bateu", "mismatched": "DIFERENTE", "failed": "não rodou",
           "sum": "{m} de {n} objetos bateram nos dois bancos · {d} diferentes · {f} não rodaram",
           "obj": "Objeto", "st": "Resultado", "rows": "Linhas", "diff": "O que difere", "metric": "Número",
           "src": "Banco antigo", "dst": "Banco novo", "none": "Nada para comparar: nenhum bloco de paridade encontrado.",
           "values": "checagem de valores pulada: {e}", "rowsfail": "amostra de linhas pulada: {e}",
           "print": "Bater é ter a mesma impressão digital: contagens, somas, primeiros e últimos valores e uma amostra de linhas iguais. Não compara todas as linhas.",
           "cut": "só {n} de {t} colunas foram comparadas. Ficaram de fora: {c}", "star": "só o total de linhas foi comparado (SELECT * ou colunas sem nome)",
           "nokey": "nenhuma coluna é única, então nenhuma linha foi comparada uma a uma", "key": "Chave `{k}`", "cols": "Colunas que diferem",
           "free": "**{n} objeto(s) a mais não comparado(s)** ({names}): a versão grátis compara 3 por vez. "
                   "Coloque sua chave do Shiftproof Pro em `SHIFTPROOF_LICENSE` para comparar todos."},
}


def markdown(results, source_name, target_name, lang="en"):
    w = WORDS["pt" if lang == "pt" else "en"]
    if not results:
        return f"## {w['head']}\n\n{w['none']}\n"
    n = len(results)
    m = sum(r["status"] == "matched" for r in results)
    d = sum(r["status"] == "mismatched" for r in results)
    f = n - m - d
    L = [f"## {w['head']}: {source_name} → {target_name}", "", w["sum"].format(m=m, n=n, d=d, f=f), "",
         f"| {w['obj']} | {w['st']} | {w['rows']} |", "|---|---|---:|"]
    icon = {"matched": "✅", "mismatched": "❌", "failed": "⚠️"}
    for r in results:
        L.append(f"| `{r['name']}` | {icon[r['status']]} {w[r['status']]} | {r.get('rows', '') if r.get('rows') is not None else ''} |")
    for r in results:
        if r["status"] == "mismatched":
            L += ["", f"### ❌ `{r['name']}`", "", f"| {w['metric']} | {w['src']} | {w['dst']} |", "|---|---:|---:|"]
            L += [f"| `{c['metric']}` | {c['source']} | {c['target']} |" for c in r["checks"] if not c["ok"]]
            if (r.get("sample") or {}).get("different"):
                L += ["", f"| {w['key'].format(k=r['sample']['key'])} | {w['cols']} |", "|---|---|"]
                L += [f"| {d['key']} | {', '.join(d['columns'])} |" for d in r["sample"]["different"][:10]]
        elif r["status"] == "failed":
            L += ["", f"### ⚠️ `{r['name']}`", "", "```", r["error"], "```"]
        if r.get("values_error"):
            L += ["", f"`{r['name']}`: " + w["values"].format(e=r["values_error"])]
        for note in _notes(r, w):
            L += ["", f"⚠️ `{r['name']}`: {note}"]
    return "\n".join(L + ["", w["print"]]) + "\n"


def _notes(r, w):
    """What a match does not cover."""
    if r["status"] == "failed" or "columns" not in r:
        return []
    out = []
    if r.get("not_compared"):
        out.append(w["cut"].format(n=r["columns"], t=r["columns"] + len(r["not_compared"]), c=", ".join(r["not_compared"])))
    if not r["columns"]:
        out.append(w["star"])
    elif r.get("sample_error"):
        out.append(w["rowsfail"].format(e=r["sample_error"]))
    elif "sample" in r and r["sample"] is None and r.get("rows"):
        out.append(w["nokey"])
    return out


def sql_hash(sql):
    """The object's SQL, whitespace, case and comments aside: tells a later pull request whether the
    code changed since it was verified."""
    s = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql or "", flags=re.S)
    return hashlib.sha256(re.sub(r"\s+", " ", s).strip().rstrip(";").lower().encode()).hexdigest()[:16]


def baseline(results, previous=None, source=None, target=None, sql_hashes=None):
    """shiftproof_verified.json: every object that matched, with when, the fingerprint hash and the hash
    of its SQL. Objects that matched before and were not run now are kept, so the list only grows."""
    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()
    objs = dict((previous or {}).get("objects", {}))
    for r in results:
        if r["status"] == "matched":
            objs[r["name"]] = {"verified_at": now, "hash": r["hash"], "rows": r.get("rows")}
            if sql_hashes and r["name"] in sql_hashes:
                objs[r["name"]]["sql"] = sql_hashes[r["name"]]
        else:
            objs.pop(r["name"], None)
    return {"tool": "shiftproof", "engine": shiftproof.ENGINE_VERSION, "source": source, "target": target,
            "updated_at": now, "objects": dict(sorted(objs.items()))}


def dialect_of(engine):
    """The SQL dialect a fingerprint is written in for an engine the user picked."""
    if engine == shiftproof.PYSPARK:
        return "spark"
    return shiftproof.PARSE_AS.get(engine, engine)

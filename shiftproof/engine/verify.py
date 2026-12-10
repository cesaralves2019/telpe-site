"""Shiftproof verify: run the parity checks on both databases and say what matched.

Runs on the user's machine with the user's own credentials; nothing goes to Telpe. Each object gets
two kinds of numbers, computed on the old engine and on the new one:
  * the fingerprint from shiftproof_checks.sql: row count, non-NULL and distinct counts per column;
  * value checks for numeric columns: SUM, MIN and MAX (this is what catches 7/2 = 3 against 3.5).
Every number must match (floating sums within a relative 1e-9).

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


def connect(url, write=False):
    """A DB-API connection for a URL (see the module help). Read only unless write (the copy's target)."""
    u = urlparse(url)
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
        qs = [q.strip() for q in re.split(r"^-- on [^\n]*:\s*$", block, flags=re.M)[1:]]
        qs = [re.sub(r";\s*$", "", q.split("\n-- ")[0].strip()) for q in qs]
        if len(qs) == 2 and all(qs):
            out.append({"name": name, "source_sql": qs[0], "target_sql": qs[1]})
    return out


def _rows(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        cols = [d[0].lower() for d in cur.description]
        return cols, cur.fetchall()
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


def same(a, b, rel=1e-9):
    a, b = _num(a), _num(b)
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


def _values_query(fp_sql, dialect, cols):
    """SUM, MIN and MAX of the numeric columns, over the same FROM as the fingerprint."""
    frm = _from(fp_sql, dialect)
    proj = []
    for i, c in enumerate(cols):
        col = exp.column(c, quoted=True)
        dbl = exp.cast(col.copy(), "DOUBLE")
        proj += [exp.alias_(exp.Sum(this=dbl), f"v{i}__sum"), exp.alias_(exp.Min(this=col.copy()), f"v{i}__min"),
                 exp.alias_(exp.Max(this=col.copy()), f"v{i}__max")]
    q = exp.Select(expressions=proj)
    q.set("from_" if "from_" in exp.Select.arg_types else "from", frm.copy())
    return q.sql(dialect)


def _sample_query(fp_sql, dialect, cols):
    q = exp.Select(expressions=[exp.column(c, quoted=True) for c in cols])
    q.set("from_" if "from_" in exp.Select.arg_types else "from", _from(fp_sql, dialect).copy())
    return q.limit(50).sql(dialect)


def _fp_columns(name, sql, dialect):
    """The column names behind a fingerprint, from its non_null aliases."""
    cols = []
    for e in sqlglot.parse_one(sql, read=dialect).expressions:
        if e.alias.endswith("__non_null") and isinstance(e.this, exp.Count) and isinstance(e.this.this, exp.Column):
            cols.append(e.this.this.name)
    return cols


def check_one(pair, src, dst, src_dialect, dst_dialect, values=True):
    """One object on both engines -> {name, status, rows, checks: [{metric, source, target, ok}], error}."""
    res = {"name": pair["name"], "status": "matched", "checks": [], "error": None}
    try:
        a = _one(src, pair["source_sql"])
    except Exception as e:
        return dict(res, status="failed", error=f"source: {str(e).splitlines()[0][:300]}")
    try:
        b = _one(dst, pair["target_sql"])
    except Exception as e:
        return dict(res, status="failed", error=f"target: {str(e).splitlines()[0][:300]}")
    for k in a:
        res["checks"].append({"metric": k, "source": _plain(a[k]), "target": _plain(b.get(k)), "ok": same(a[k], b.get(k))})
    res["rows"] = _plain(a.get("row_count"))
    if values:
        try:
            cols = _fp_columns(pair["name"], pair["target_sql"], dst_dialect)
            scols = _fp_columns(pair["name"], pair["source_sql"], src_dialect)
            # numeric columns, judged by the values the old engine returns
            _, rows = _rows(src, _sample_query(pair["source_sql"], src_dialect, scols)) if scols else ([], [])
            numeric = [i for i in range(len(scols))
                       if any(isinstance(r[i], (int, float, decimal.Decimal)) and not isinstance(r[i], bool) for r in rows)
                       and all(r[i] is None or isinstance(r[i], (int, float, decimal.Decimal)) for r in rows)]
            if numeric and len(cols) == len(scols):
                va = _one(src, _values_query(pair["source_sql"], src_dialect, [scols[i] for i in numeric]))
                vb = _one(dst, _values_query(pair["target_sql"], dst_dialect, [cols[i] for i in numeric]))
                for j, i in enumerate(numeric):
                    for m in ("sum", "min", "max"):
                        k = f"v{j}__{m}"
                        res["checks"].append({"metric": f"{scols[i].lower()}__{m}", "source": _plain(va.get(k)),
                                              "target": _plain(vb.get(k)), "ok": same(va.get(k), vb.get(k))})
        except Exception as e:  # value checks are a bonus: the fingerprint still stands
            res["values_error"] = str(e).splitlines()[0][:200]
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


def verify(pairs, src, dst, src_dialect, dst_dialect, values=True, progress=None):
    out = []
    for p in pairs:
        r = check_one(p, src, dst, src_dialect, dst_dialect, values)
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
           "values": "value checks skipped: {e}",
           "free": "**{n} more object(s) not compared** ({names}): the free version compares 3 per run. "
                   "Set `SHIFTPROOF_LICENSE` to your Shiftproof Pro key to compare all of them."},
    "pt": {"head": "Prova de paridade do Shiftproof", "matched": "bateu", "mismatched": "DIFERENTE", "failed": "não rodou",
           "sum": "{m} de {n} objetos bateram nos dois bancos · {d} diferentes · {f} não rodaram",
           "obj": "Objeto", "st": "Resultado", "rows": "Linhas", "diff": "O que difere", "metric": "Número",
           "src": "Banco antigo", "dst": "Banco novo", "none": "Nada para comparar: nenhum bloco de paridade encontrado.",
           "values": "checagem de valores pulada: {e}",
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
        elif r["status"] == "failed":
            L += ["", f"### ⚠️ `{r['name']}`", "", "```", r["error"], "```"]
        if r.get("values_error"):
            L += ["", f"`{r['name']}`: " + w["values"].format(e=r["values_error"])]
    return "\n".join(L) + "\n"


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

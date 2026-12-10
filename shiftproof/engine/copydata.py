"""Shiftproof copy: move tables from the old database to the new one, from the user's machine (Pro).

Rows are read in batches from the old database and written to the new one with the drivers of
verify.py (same connection URLs). The table is created on the new database from the values it sees
(whole numbers, decimals, text, dates, timestamps, booleans, bytes). Then the row counts on both sides
are compared. For very big tables the native route in copy/01_unload_*.sql and 02_load_*.sql is faster.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import sys

from sqlglot import exp

import verify as V

BATCH = 5000


def _type(values):
    """The narrowest column type that holds every value seen."""
    vals = [v for v in values if v is not None]
    if not vals:
        return exp.DataType.build("TEXT")
    if all(isinstance(v, bool) for v in vals):
        return exp.DataType.build("BOOLEAN")
    if all(isinstance(v, int) and not isinstance(v, bool) for v in vals):
        return exp.DataType.build("BIGINT")
    if all(isinstance(v, (int, decimal.Decimal)) and not isinstance(v, bool) for v in vals):
        scale = max((-v.as_tuple().exponent if isinstance(v, decimal.Decimal) and v.as_tuple().exponent < 0 else 0) for v in vals)
        return exp.DataType.build(f"DECIMAL(38, {min(scale, 18)})")
    if all(isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool) for v in vals):
        return exp.DataType.build("DOUBLE")
    if all(isinstance(v, _dt.datetime) for v in vals):
        return exp.DataType.build("TIMESTAMP")
    if all(isinstance(v, _dt.date) and not isinstance(v, _dt.datetime) for v in vals):
        return exp.DataType.build("DATE")
    if all(isinstance(v, (bytes, bytearray, memoryview)) for v in vals):
        return exp.DataType.build("VARBINARY")
    return exp.DataType.build("TEXT")


def _paramstyle(conn):
    mod = sys.modules.get(type(conn).__module__.split(".")[0])
    return getattr(mod, "paramstyle", "qmark")


def _marks(n, style):
    if style == "qmark":
        return ", ".join("?" * n)
    if style == "numeric":
        return ", ".join(f":{i + 1}" for i in range(n))
    if style == "named":
        return ", ".join(f":c{i}" for i in range(n))
    if style == "pyformat":
        return ", ".join(f"%(c{i})s" for i in range(n))
    return ", ".join(["%s"] * n)


def _rows_for(style, rows):
    if style in ("named", "pyformat"):
        return [{f"c{i}": v for i, v in enumerate(r)} for r in rows]
    return [tuple(r) for r in rows]


def _plain(v):
    return bytes(v) if isinstance(v, memoryview) else v


def copy_table(src, dst, table, src_dialect, dst_dialect, replace=False, progress=None):
    """One table. Returns {table, rows_source, rows_target, ok, error}."""
    res = {"table": table, "rows_source": None, "rows_target": None, "ok": False, "error": None}
    t_src = exp.to_table(table).sql(src_dialect)
    t_dst = exp.to_table(table)
    cur = src.cursor()
    try:
        cur.execute(f"SELECT * FROM {t_src}")
        cols = [d[0] for d in cur.description]
        first = cur.fetchmany(BATCH)
    except Exception as e:
        return dict(res, error=f"source: {str(e).splitlines()[0][:300]}")
    if isinstance(dst, V._SparkConn):
        return _to_spark(src, dst, cur, cols, first, table, t_src, t_dst, src_dialect, dst_dialect, res, replace)
    try:
        dc = dst.cursor()
        if t_dst.args.get("db"):
            schema = exp.Table(this=t_dst.args["db"], db=t_dst.args.get("catalog"))
            if dst_dialect not in ("sqlite",):
                try:
                    dc.execute(f"CREATE SCHEMA IF NOT EXISTS {schema.sql(dst_dialect)}")
                except Exception:
                    pass   # the schema may exist already or need rights we do not have: the table step will tell
        if replace:
            dc.execute(f"DROP TABLE IF EXISTS {t_dst.sql(dst_dialect)}")
        defs = [exp.ColumnDef(this=exp.to_identifier(c, quoted=True), kind=_type([r[i] for r in first])) for i, c in enumerate(cols)]
        dc.execute(exp.Create(this=exp.Schema(this=t_dst.copy(), expressions=defs), kind="TABLE", exists=not replace).sql(dst_dialect))
        style = _paramstyle(dst)
        ins = f"INSERT INTO {t_dst.sql(dst_dialect)} ({', '.join(exp.to_identifier(c, quoted=True).sql(dst_dialect) for c in cols)}) VALUES ({_marks(len(cols), style)})"
        n, batch = 0, first
        while batch:
            dc.executemany(ins, _rows_for(style, [[_plain(v) for v in r] for r in batch]))
            n += len(batch)
            if progress:
                progress(table, n)
            batch = cur.fetchmany(BATCH)
        try:
            dst.commit()
        except Exception:
            pass   # autocommit drivers
    except Exception as e:
        return dict(res, error=f"target: {str(e).splitlines()[0][:300]}")
    finally:
        try:
            cur.close()
        except Exception:
            pass
    # the proof that every row arrived
    try:
        a = V._one(src, f"SELECT COUNT(*) AS n FROM {t_src}")["n"]
        b = V._one(dst, f"SELECT COUNT(*) AS n FROM {t_dst.sql(dst_dialect)}")["n"]
    except Exception as e:
        return dict(res, error=f"count: {str(e).splitlines()[0][:300]}")
    return dict(res, rows_source=int(a), rows_target=int(b), ok=int(a) == int(b))


def _to_spark(src, dst, cur, cols, first, table, t_src, t_dst, src_dialect, dst_dialect, res, replace):
    """Spark has no INSERT with parameters: the rows become a DataFrame and are saved as a table."""
    from pyspark.sql import types as T
    rows = list(first)
    while True:
        b = cur.fetchmany(BATCH)
        if not b:
            break
        rows += b
    m = {"BIGINT": T.LongType(), "DOUBLE": T.DoubleType(), "BOOLEAN": T.BooleanType(), "DATE": T.DateType(),
         "TIMESTAMP": T.TimestampType(), "VARBINARY": T.BinaryType(), "TEXT": T.StringType()}
    fields = []
    for i, c in enumerate(cols):
        ty = _type([r[i] for r in rows]).sql("spark").upper()
        st = T.DecimalType(38, int(ty.split(",")[1].strip(" )"))) if ty.startswith("DECIMAL") else m.get(ty.split("(")[0], T.StringType())
        fields.append(T.StructField(c, st, True))
    try:
        if t_dst.args.get("db"):
            dst.s.sql(f"CREATE DATABASE IF NOT EXISTS {exp.to_identifier(t_dst.args['db'].name).sql('spark')}")
        df = dst.s.createDataFrame([tuple(_plain(v) for v in r) for r in rows], T.StructType(fields))
        df.write.mode("overwrite" if replace else "errorifexists").saveAsTable(t_dst.sql("spark"))
        a = V._one(src, f"SELECT COUNT(*) AS n FROM {t_src}")["n"]
        b = V._one(dst, f"SELECT COUNT(*) AS n FROM {t_dst.sql('spark')}")["n"]
    except Exception as e:
        return dict(res, error=f"target: {str(e).splitlines()[0][:300]}")
    return dict(res, rows_source=int(a), rows_target=int(b), ok=int(a) == int(b))


def markdown(results, sname, tname, lang="en"):
    pt = lang == "pt"
    ok = sum(r["ok"] for r in results)
    L = [f"## {'Cópia dos dados' if pt else 'Data copy'}: {sname} → {tname}", "",
         (f"{ok} de {len(results)} tabelas copiadas com o mesmo total de linhas." if pt
          else f"{ok} of {len(results)} tables copied with the same row count."), "",
         f"| {'Tabela' if pt else 'Table'} | {'Linhas antes' if pt else 'Rows (old)'} | {'Linhas depois' if pt else 'Rows (new)'} | |",
         "|---|---:|---:|---|"]
    for r in results:
        mark = "✅" if r["ok"] else "❌"
        extra = f" {r['error']}" if r["error"] else ""
        L.append(f"| `{r['table']}` | {r['rows_source'] if r['rows_source'] is not None else ''} | "
                 f"{r['rows_target'] if r['rows_target'] is not None else ''} | {mark}{extra} |")
    return "\n".join(L) + "\n"

"""The pass rate per route, on SQL that is not ours.

The queries (sources.json) are TPC-H and TPC-DS, in two published editions, and two public dbt projects. They are
downloaded, checked against a sha256 and never copied into this repository. The data is Trino's own tpch and tpcds
generator at its smallest scale, and the seeds of the dbt projects, copied to every engine.

For each route old -> new, both engines real:
  1. a query counts when the old engine runs it exactly as published (the Spark edition first, then the other one);
  2. Shiftproof converts it, and the new engine runs the result;
  3. the rows have to be the same: numbers within one part in a billion, order ignored.
Every query ends as: same, refused (Shiftproof says error), warned (different or refused by the new engine, with a
warning) or silent (different or refused by the new engine, and Shiftproof said nothing).

    CORPUS_ENGINES="trino=trino://127.0.0.1:8080/memory/default postgres=postgres://..." python shiftproof/corpus/run.py

Trino has to be there (it makes the data, in its memory connector: set memory.max-data-per-node=1500MB). The result goes to corpus/results.json, which demo.html shows.
"""
import collections
import concurrent.futures as cf
import csv
import datetime as dt
import decimal
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import shiftproof as S  # noqa: E402
import verify as V  # noqa: E402

CACHE = os.environ.get("CORPUS_CACHE", os.path.join(tempfile.gettempdir(), "shiftproof-corpus"))
SECONDS = 20  # a query slower than this on either side does not count
TPCH_PREFIX = {"customer": "c", "lineitem": "l", "nation": "n", "orders": "o", "part": "p", "partsupp": "ps", "region": "r", "supplier": "s"}
TYPES = {"int": {"oracle": "NUMBER(10)"}, "bigint": {"oracle": "NUMBER(19)"},
         "decimal": {"oracle": "NUMBER"}, "text": {"spark": "STRING", "oracle": "VARCHAR2(200)"}}
DROP_SCHEMA = {"duckdb": " CASCADE", "postgres": " CASCADE", "spark": " CASCADE"}


# ---------------------------------------------------------------- the queries

def fetch(source):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, source["id"])
    if not os.path.exists(path):
        urllib.request.urlretrieve(source["url"], path + ".part")
        os.replace(path + ".part", path)
    with open(path, "rb") as fh:
        if hashlib.sha256(fh.read()).hexdigest() != source["sha256"]:
            raise SystemExit(f"{source['id']}: the download is not the file sources.json names")
    return path


def queries():
    """{suite: {query id: [text in each edition]}} for TPC-H and TPC-DS, and the files of the dbt projects."""
    src = {s["id"]: fetch(s) for s in json.load(open(os.path.join(HERE, "sources.json"), encoding="utf-8"))}
    out = {"tpch": collections.defaultdict(list), "tpcds": collections.defaultdict(list)}
    with zipfile.ZipFile(src["spark"]) as z:
        for n in sorted(z.namelist()):
            if m := re.fullmatch(r"(tpch|tpcds)/(q\d+[ab]?)\.sql", n):
                out[m[1]][m[2]].append(z.read(n).decode().strip().rstrip(";"))
    with tarfile.open(src["sqlglot"]) as t:
        for suite, name in (("tpch", "tpc-h"), ("tpcds", "tpc-ds")):
            text = next(t.extractfile(m) for m in t if m.name.endswith(f"/{name}.sql")).read().decode()
            for block in re.split(r"^-- TPC-(?:H|DS) ", text, flags=re.M)[1:]:
                num, body = block.split("\n", 1)
                sql = re.sub(r"^(#|--).*$", "", body, flags=re.M).split(";")[0].strip()
                out[suite][f"q{num.strip()}"].append(sql)
    projects = {}
    with tarfile.open(src["sqlmesh"]) as t:
        for m in t:
            for name, root in (("jaffle_shop", "/tests/fixtures/dbt/jaffle_shop_duckdb/"), ("sushi", "/examples/sushi_dbt/")):
                if root in m.name and m.isfile() and m.name.endswith((".sql", ".yml", ".csv")) and "/packages/" not in m.name:
                    projects.setdefault(name, {})[m.name.split(root)[1]] = t.extractfile(m).read().decode()
    return out, projects


# ---------------------------------------------------------------- the data

def tpc_tables(trino):
    """{suite: {table: (columns, rows)}} from Trino's generators; the TPC-H names get their standard prefix back."""
    cur = trino.cursor()

    def ask(sql):
        cur.execute(sql)
        return cur.fetchall()
    out = {}
    for suite in ("tpch", "tpcds"):
        cols = collections.defaultdict(list)
        for t, c, ty in ask(f"SELECT table_name, column_name, data_type FROM {suite}.information_schema.columns WHERE table_schema = 'tiny' ORDER BY table_name, ordinal_position"):
            if t != "dbgen_version":
                cols[t].append((c, "text" if "char" in ty else "decimal(15,2)" if ty == "double" else "int" if ty == "integer" else ty))
        out[suite] = {}
        for t, cs in cols.items():
            pick = ", ".join(f"RTRIM(CAST({c} AS VARCHAR))" if ty == "text" else f"CAST({c} AS {ty})" for c, ty in cs)
            where = ""
            if t == "customer_demographics":  # 1.9 million rows at every scale: only the ones the other tables point to
                used = " UNION ".join(f"SELECT {c} FROM tpcds.tiny.{t2}" for t2, c in (
                    ("customer", "c_current_cdemo_sk"), ("store_sales", "ss_cdemo_sk"), ("catalog_sales", "cs_bill_cdemo_sk"), ("catalog_returns", "cr_returning_cdemo_sk"),
                    ("web_sales", "ws_bill_cdemo_sk"), ("web_returns", "wr_refunded_cdemo_sk"), ("web_returns", "wr_returning_cdemo_sk")))
                where = f" WHERE cd_demo_sk IN ({used})"
            names = [(f"{TPCH_PREFIX[t]}_{c}" if suite == "tpch" else c, ty) for c, ty in cs]
            out[suite][t] = (names, ask(f"SELECT {pick} FROM {suite}.tiny.{t}{where}"))
    return out


def seeds(project):
    out = {}
    for path, text in project.items():
        if path.startswith("seeds/") and path.endswith(".csv"):
            rows = list(csv.reader(io.StringIO(text)))
            cols = []
            for i, name in enumerate(rows[0]):
                vals = [r[i] for r in rows[1:] if r[i]]
                kind = ("bigint" if all(re.fullmatch(r"-?\d+", v) for v in vals) else "decimal(15,2)" if all(re.fullmatch(r"-?\d+\.\d+|-?\d+", v) for v in vals)
                        else "date" if name != "ds" and all(re.fullmatch(r"\d{4}-\d\d-\d\d", v) for v in vals) else "text")
                cols.append((name, kind))
            conv = {"bigint": int, "decimal(15,2)": decimal.Decimal, "date": dt.date.fromisoformat, "text": str}
            out[path[6:-4]] = (cols, [[conv[k](v) if v else None for v, (_, k) in zip(r, cols)] for r in rows[1:]])
    return out


def use(engine, conn, suite):
    """The suite's own schema (its own database on SQL Server, its own user on Oracle)."""
    run(conn, {"postgres": f"SET search_path TO corpus_{suite}", "oracle": f"ALTER SESSION SET CURRENT_SCHEMA = corpus_{suite}",
               "duckdb": f"USE corpus_{suite}"}.get(engine, f"USE corpus_{suite}" if engine != "trino" else f"USE memory.corpus_{suite}"))


def run(conn, sql, rows=False):
    cur = conn if "duckdb" in type(conn).__module__ else conn.cursor()  # a DuckDB cursor forgets the USE
    cur.execute(sql)
    if rows or type(conn).__module__.startswith("trino"):  # Trino only does the work when the rows are read
        return cur.fetchall()


def load(engine, conn, suite, tables):
    s = f"corpus_{suite}"
    try:
        if engine == "trino":
            for t, kind in run(conn, f"SELECT table_name, table_type FROM memory.information_schema.tables WHERE table_schema = '{s}'"):
                run(conn, f"DROP {'VIEW' if kind == 'VIEW' else 'TABLE'} memory.{s}.{t}")
        run(conn, {"tsql": f"DROP DATABASE IF EXISTS {s}", "mysql": f"DROP DATABASE IF EXISTS {s}", "oracle": f"DROP USER {s} CASCADE"}
            .get(engine, f"DROP SCHEMA IF EXISTS {s}{DROP_SCHEMA.get(engine, '')}"))
    except Exception:
        pass
    run(conn, {"tsql": f"CREATE DATABASE {s}", "oracle": f"CREATE USER {s} NO AUTHENTICATION QUOTA UNLIMITED ON USERS"}.get(engine, f"CREATE SCHEMA {s}"))
    use(engine, conn, suite)
    for t, (cols, rows) in tables.items():
        ddl = ", ".join(f"{c} " + (TYPES.get(ty.split('(')[0], {}).get(engine) or ("VARCHAR(200)" if ty == "text" else ty)) for c, ty in cols)
        marks = ", ".join(["%s"] * len(cols))
        if engine in ("duckdb", "spark"):
            path = os.path.join(CACHE, f"{engine}-{suite}-{t}.csv")
            with open(path, "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerows([["\\N" if v is None else v for v in r] for r in rows])
            if engine == "duckdb":
                run(conn, f"CREATE TABLE {t} ({ddl})")
                run(conn, f"COPY {t} FROM '{path}' (NULLSTR '\\N')")
            else:
                conn.s.read.csv(path, schema=ddl, nullValue="\\N", emptyValue="", escape='"').coalesce(1).write.saveAsTable(t)
            os.remove(path)
        elif engine == "trino":  # it makes TPC data itself, much faster than reading it back
            if suite in ("tpch", "tpcds"):
                pick = ", ".join((f"CAST(RTRIM(CAST({c0} AS VARCHAR)) AS VARCHAR(200))" if ty == "text" else f"CAST({c0} AS {ty})") + f" AS {c}"
                                 for (c, ty) in cols for c0 in [c.split("_", 1)[1] if suite == "tpch" else c])
                keep = f" WHERE cd_demo_sk IN ({', '.join(str(r[0]) for r in rows)})" if t == "customer_demographics" and len(rows) < 30000 else ""
                run(conn, f"CREATE TABLE {t} AS SELECT {pick} FROM {suite}.tiny.{t}{keep}")
            else:
                run(conn, f"CREATE TABLE {t} ({ddl})")
                for i in range(0, len(rows), 500):
                    run(conn, f"INSERT INTO {t} VALUES " + ", ".join("(" + ", ".join(literal(v) for v in r) + ")" for r in rows[i:i + 500]))
        else:
            run(conn, f"CREATE TABLE {t} ({ddl})")
            cur = conn.cursor()
            if engine == "postgres":
                with cur.copy(f"COPY {t} FROM STDIN") as cp:
                    for r in rows:
                        cp.write_row(r)
            elif engine == "tsql":
                conn.bulk_copy(t, [tuple(dt.datetime.combine(v, dt.time(0)) if isinstance(v, dt.date) else v for v in r) for r in rows], tablock=True)
            else:
                ins = f"INSERT INTO {t} VALUES ({marks if engine == 'mysql' else ', '.join(f':{i + 1}' for i in range(len(cols)))})"
                for i in range(0, len(rows), 20000):
                    cur.executemany(ins, [tuple(r) for r in rows[i:i + 20000]])
            conn.commit()
        if engine == "mysql" and (keys := [c for c, _ in cols if c.endswith(("_sk", "key"))]):  # without them it needs hours
            run(conn, f"ALTER TABLE {t} " + ", ".join(f"ADD INDEX ({c})" for c in keys) + ", ALGORITHM=INPLACE")
    if engine == "postgres":
        run(conn, "ANALYZE")


def literal(v):
    return "NULL" if v is None else f"DATE '{v}'" if isinstance(v, dt.date) else str(v) if isinstance(v, (int, decimal.Decimal)) else "'" + v.replace("'", "''") + "'"


# ---------------------------------------------------------------- running and comparing

def rows_of(conn, sql):
    """(rows, None) or (None, the engine's words)."""
    try:
        out = run(conn, sql, rows=True)
        return [tuple(plain(v) for v in r) for r in out], None
    except Exception as e:
        return None, re.sub(r"\s+", " ", str(e)).strip()[:300] or type(e).__name__


def plain(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float, decimal.Decimal)):
        return float(v)
    if isinstance(v, dt.datetime) and v.time() == dt.time(0):
        return v.date().isoformat()
    return v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v


def same(a, b):
    if len(a) != len(b):
        return False
    key = lambda r: ([str(v) for v in r if not isinstance(v, float)], [round(v, 3) for v in r if isinstance(v, float)])  # noqa: E731
    return all(len(x) == len(y) and all(V.same(p, q) for p, q in zip(x, y)) for x, y in zip(sorted(a, key=key), sorted(b, key=key)))


def why_different(a, b):
    if len(a) != len(b):
        return f"{len(a)} rows on the old engine, {len(b)} on the new one"
    key = lambda r: ([str(v) for v in r if not isinstance(v, float)], [round(v, 3) for v in r if isinstance(v, float)])  # noqa: E731
    for x, y in zip(sorted(a, key=key), sorted(b, key=key)):
        for i, (p, q) in enumerate(zip(x, y)):
            if not V.same(p, q):
                return f"column {i + 1}: {p!r} on the old engine, {q!r} on the new one"
    return "a different number of columns"


NO_LIMIT = re.compile(r"\s+LIMIT\s+\d+\s*$", re.I)


def convert(job):
    a, b, qid, sql = job
    r = json.loads(S.convert(sql, json.dumps({"source": a, "target": b, "output": "sql"})))
    it = r["items"][0]
    return a, b, qid, it.get("target_sql") or "", [(f["code"], f["level"]) for f in it["findings"]], len(r["items"])


def too_slow(why):
    return bool(why) and bool(re.search(r"timeout|time limit|maximum statement execution|exceeded", why, re.I))


def outcome(findings, ok):
    levels = {lv for _, lv in findings}
    return "refused" if "error" in levels else "same" if ok else "warned" if "warning" in levels else "silent"


def connect(engine, url):
    conn = V.connect(url, write=True)
    if engine == "spark":
        conn.s.conf.set("spark.sql.shuffle.partitions", "4")
    elif engine == "postgres":
        conn.autocommit = True  # a refused query must not undo the search_path
        run(conn, f"SET statement_timeout = '{SECONDS}s'")
    elif engine == "mysql":
        run(conn, f"SET SESSION max_execution_time = {SECONDS * 1000}")
    elif engine == "tsql":
        conn.autocommit(True)  # CREATE DATABASE is refused inside a transaction
    elif engine == "trino":
        run(conn, f"SET SESSION query_max_execution_time = '{SECONDS}s'")
    return conn


# ---------------------------------------------------------------- dbt

def render(files, vars_):
    """dbt's Jinja for a first run, with ref() and source() giving the plain table name."""
    import jinja2
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined, extensions=["jinja2.ext.do"])
    fn = {"config": lambda *a, **k: "", "ref": lambda *a, **k: a[-1] + (f"_v{k.get('v') or k.get('version')}" if k else ""),
          "source": lambda s, t: t, "var": lambda k, d=None: vars_.get(k, d), "is_incremental": lambda: False, "return": lambda v: v}
    macros = "\n".join(t for p, t in files.items() if p.startswith("macros/") and "return(" not in t.split("incremental_dates")[0])
    out = {}
    for p, t in files.items():
        if p.startswith("models/") and p.endswith(".sql"):
            out[p.rsplit("/", 1)[-1][:-4]] = env.from_string(macros + "\n" + t).render(**fn).strip()
    return out


def in_order(models):
    done, left = [], dict(models)
    while left:
        ready = [m for m, sql in left.items() if not any(re.search(rf"\b(from|join)\s+[\"`]?{o}\b", sql, re.I) for o in left if o != m)]
        for m in ready or list(left):
            done.append((m, left.pop(m)))
    return done


def dbt_route(name, files, a, ca, b, cb):
    """One dbt project on a route: every model a view, on both sides, in dependency order."""
    suite, vars_ = f"dbt_{name}", {"top_waiters:limit": 10}
    r = json.loads(S.convert_dbt(json.dumps([{"path": p, "text": t} for p, t in files.items() if not p.endswith(".csv")]), json.dumps({"source": a, "target": b})))
    new = {}
    for f in r["files"]:
        for p in files:
            if f["path"].endswith("/" + p) or f["path"] == p:
                new[p] = f["content"]
    found = {it["name"].split(".")[-1]: [(f.get("code", "jinja"), f["level"]) for f in it["findings"]] for it in r["items"]}
    old_m, new_m, out = in_order(render(files, vars_)), render(new, vars_), []
    use(a, ca, suite)
    use(b, cb, suite)
    broken = set()
    for m, sql in old_m:
        if any(re.search(rf"\b{b0}\b", sql) for b0 in broken):  # it reads a model that failed: nothing to learn from it
            broken.add(m)
            out.append({"id": f"{name}/{m}", "outcome": "skipped"})
            continue
        run(ca, f"CREATE OR REPLACE VIEW {m} AS {sql}")
        old, _ = rows_of(ca, f"SELECT * FROM {m}")
        try:
            run(cb, f"CREATE OR REPLACE VIEW {m} AS {new_m[m]}")
            got, why = rows_of(cb, f"SELECT * FROM {m}")
        except Exception as e:
            got, why = None, re.sub(r"\s+", " ", str(e))[:300]
        ok = got is not None and same(old, got)
        fs = found.get(m, [])
        if got is None:
            broken.add(m)
        out.append({"id": f"{name}/{m}", "rows": len(old), "outcome": outcome(fs, ok), "why": None if ok else why or why_different(old, got), "codes": codes(fs)})
    return out


def codes(fs):
    return sorted({c for c, lv in fs if lv in ("warning", "error")})


# ---------------------------------------------------------------- the whole run

def main():
    urls = dict(p.split("=", 1) for p in os.environ.get("CORPUS_ENGINES", "").split())
    if "trino" not in urls:
        print("set CORPUS_ENGINES; Trino is needed to make the data", file=sys.stderr)
        return 2
    t0 = time.time()

    def say(*x):
        print(f"[{time.time() - t0:5.0f}s]", *x, flush=True)
    suites, projects = queries()
    urls.setdefault("duckdb", f"duckdb:///{CACHE}/corpus.duckdb")
    conns = {}
    data = tpc_tables(connect("trino", urls["trino"]))
    for name, files in projects.items():
        data[f"dbt_{name}"] = seeds(files)
    say("data:", {s: sum(len(r) for _, r in ts.values()) for s, ts in data.items()})

    def setup(engine):
        c = conns[engine] = connect(engine, urls[engine])
        if engine in os.environ.get("CORPUS_REUSE", "").split():  # the tables of the last run are still there
            return
        for suite, tables in data.items():
            if engine in ("tsql", "oracle") and suite.startswith("dbt"):
                continue
            load(engine, c, suite, tables)
        say("loaded", engine)
    with cf.ThreadPoolExecutor(len(urls)) as pool:
        list(pool.map(setup, urls))
    data.clear()

    # 1. each old engine runs the queries exactly as published
    base = {}

    def published(engine):
        c, n = conns[engine], 0
        for suite, qs in suites.items():
            use(engine, c, suite)
            for qid, editions in qs.items():
                for sql in editions:
                    rows, why = rows_of(c, sql)
                    if rows is not None:
                        base[(engine, f"{suite}/{qid}")] = (sql, rows)
                        n += 1
                        break
        say(engine, "runs", n, "of", sum(len(q) for q in suites.values()), "as published")
    with cf.ThreadPoolExecutor(len(conns)) as pool:
        list(pool.map(published, conns))

    # 2. convert, one process per core
    routes = [(a, b) for a in conns for b in conns if a != b and S.level(a, b) != "experimental"]
    jobs = [(a, b, qid, sql) for (a, qid), (sql, _) in sorted(base.items()) for a2, b in routes if a2 == a]
    with cf.ProcessPoolExecutor(os.cpu_count()) as pool:
        done = list(pool.map(convert, jobs, chunksize=20))
    say("converted", len(done))

    # 3. each new engine runs what it got
    results = {r: [] for r in routes}

    def judge(engine):
        c, seen = conns[engine], {}
        for suite in suites:
            use(engine, c, suite)

            def ask(sql):
                if sql not in seen:
                    seen[sql] = rows_of(c, sql)
                return seen[sql]
            for a, b, qid, sql, fs, n in done:
                if b != engine or not qid.startswith(suite + "/"):
                    continue
                old_sql, old = base[(a, qid)]
                got, why = ask(sql)
                if too_slow(why):
                    results[(a, b)].append({"id": qid, "outcome": "skipped"})
                    continue
                ok = got is not None and same(old, got)
                if got is not None and not ok and NO_LIMIT.search(old_sql) and NO_LIMIT.search(sql):
                    # rows tied at the LIMIT: any of them is right, so the whole result is compared
                    pending.append((a, b, qid, old_sql, sql, fs, old, got))
                    continue
                results[(a, b)].append({"id": qid, "rows": len(old), "outcome": outcome(fs, ok), "why": None if ok else why or why_different(old, got), "codes": codes(fs)})
        say("judged", engine)
    pending = []
    with cf.ThreadPoolExecutor(len(conns)) as pool:
        list(pool.map(judge, {b for _, b in routes}))
    asked = {}

    def whole(engine):  # the same query comes back once per target: each engine runs it once
        for suite, sql in sorted({(p[2].split("/")[0], NO_LIMIT.sub("", q)) for p in pending for e, q in ((p[0], p[3]), (p[1], p[4])) if e == engine}):
            use(engine, conns[engine], suite)
            asked[(engine, suite, sql)] = rows_of(conns[engine], sql)[0]
    with cf.ThreadPoolExecutor(len(conns)) as pool:
        list(pool.map(whole, conns))
    for a, b, qid, old_sql, sql, fs, old, got in pending:
        x, y = (asked[(e, qid.split("/")[0], NO_LIMIT.sub("", q))] for e, q in ((a, old_sql), (b, sql)))
        ok = x is not None and y is not None and same(x, y)
        why = None if ok else why_different(x, y) if x is not None and y is not None else why_different(old, got)
        results[(a, b)].append({"id": qid, "rows": len(old), "outcome": outcome(fs, ok), "why": why, "codes": codes(fs)})
    say("checked", len(pending), "without LIMIT")
    for a, b in routes:
        if a == "duckdb":
            for name, files in projects.items():
                results[(a, b)] += dbt_route(name, files, a, conns[a], b, conns[b])
    say("dbt done")

    out = []
    for (a, b), rs in results.items():
        n = collections.Counter(r["outcome"] for r in rs)
        counted = len(rs) - n["skipped"]
        out.append({"from": a, "to": b, "level": S.level(a, b), "queries": counted, "with_rows": sum(bool(r.get("rows")) for r in rs), "skipped": n["skipped"],
                    "same": n["same"], "refused": n["refused"], "warned": n["warned"], "silent": n["silent"],
                    "failures": sorted((r for r in rs if r["outcome"] not in ("same", "skipped")), key=lambda r: r["id"])})
    out.sort(key=lambda r: (r["level"] != "verified", -r["queries"], r["from"], r["to"]))
    total = sum(len(q) for q in suites.values()) + sum(1 for p in projects.values() for f in p if f.startswith("models/") and f.endswith(".sql"))
    run_url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}" if os.environ.get("GITHUB_RUN_ID") else None
    with open(os.path.join(HERE, "results.json"), "w", encoding="utf-8") as fh:
        json.dump({"generated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(), "engine": S.ENGINE_VERSION, "run": run_url,
                   "corpus": total, "routes": out}, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    for r in out:
        say(f"{r['from']:>9} -> {r['to']:<9} {r['level']:<9} {r['same']:>3}/{r['queries']:<3} same · refused {r['refused']} · warned {r['warned']} · silent {r['silent']} · skipped {r['skipped']} · with rows {r['with_rows']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

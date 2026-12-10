"""The proof behind the demo: real PostgreSQL, real Spark, the same data in both.

For every view of the Northbay project (demo/northbay), in dependency order:
  1. the view is created on PostgreSQL as written;
  2. it is converted twice to Databricks SQL: a plain conversion (sqlglot, what most converters do)
     and Shiftproof;
  3. both versions are created on Spark (databases `plain` and `shiftproof`);
  4. the parity checks Shiftproof writes for the view (row count, non-NULL and distinct counts, sums,
     minimums and maximums per column) run on PostgreSQL and on each Spark version.

The result goes to demo/proof.json, which the demo page shows. Run by the "Shiftproof live engines"
workflow:  PROVE_SOURCE=postgres://... python shiftproof/demo/prove.py
"""
import datetime as dt
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import sqlglot  # noqa: E402

import copydata as C  # noqa: E402
import shiftproof as S  # noqa: E402
import verify as V  # noqa: E402

PROJECT = os.path.join(HERE, "northbay")
TARGET = "databricks"

DDL = {
    "customers": "CREATE TABLE customers (id INTEGER, name TEXT, email TEXT, country TEXT, signup_date DATE, segment TEXT)",
    "products": "CREATE TABLE products (id INTEGER, name TEXT, category TEXT)",
    "orders": "CREATE TABLE orders (id INTEGER, customer_id INTEGER, created_at TIMESTAMP, status TEXT, amount_cents INTEGER, "
              "qty INTEGER, coupon TEXT, channel TEXT)",
    "order_items": "CREATE TABLE order_items (order_id INTEGER, product_id INTEGER, qty INTEGER, unit_price NUMERIC(10,2))",
}


def seed():
    """Made-up but realistic data, the same every run: messy statuses, missing coupons, odd cents."""
    r = random.Random(20261210)
    segs, countries, domains = ["retail", "smb", "enterprise"], ["ie", "pt", "br", "gb", "es"], ["mail.com", "corp.io", "web.net"]
    customers = [(i, f"Customer {i}", f"c{i}@{domains[i % 3]}", countries[i % 5], dt.date(2025, 1, 1) + dt.timedelta(days=r.randrange(500)),
                  segs[i % 3]) for i in range(1, 121)]
    cats = ["shoes", "bags", "coats", "hats", "socks"]
    products = [(i, f"Product {i}", cats[i % 5]) for i in range(1, 41)]
    statuses = ["paid", "Paid", " paid ", "cancelled", "refunded", "PAID", "pending"]
    orders, items = [], []
    start = dt.datetime(2026, 9, 1, 8, 0)
    for i in range(1, 901):
        qty = r.randrange(1, 8)
        orders.append((i, r.randrange(1, 121), start + dt.timedelta(minutes=97 * i + r.randrange(60)), statuses[r.randrange(len(statuses))],
                       r.randrange(1500, 48000) + 5 * (i % 3), qty, None if r.random() < 0.45 else f"SAVE{r.randrange(5, 30)}",
                       ["web", "store", "app"][r.randrange(3)]))
        for k in range(r.randrange(1, 4)):
            items.append((i, r.randrange(1, 41), r.randrange(1, 4), round(r.randrange(499, 19999) / 100 + 0.005 * (k % 2), 2)))
    return {"customers": customers, "products": products, "orders": orders, "order_items": items}


def files():
    out = []
    for folder in ("staging", "marts", "reports", "procedures"):
        for name in sorted(os.listdir(os.path.join(PROJECT, folder))):
            with open(os.path.join(PROJECT, folder, name), encoding="utf-8") as fh:
                out.append({"path": f"{folder}/{name}", "text": fh.read()})
    return out


def run(conn, sql):
    cur = conn.cursor()
    cur.execute(sql)
    try:
        cur.fetchall()
    except Exception:
        pass
    try:
        conn.commit()
    except Exception:
        pass


def first_line(e):
    return str(e).strip().splitlines()[0][:220] if str(e).strip() else type(e).__name__


def main():
    src_url = os.environ.get("PROVE_SOURCE", "")
    if not src_url:
        print("set PROVE_SOURCE to a PostgreSQL URL", file=sys.stderr)
        return 2
    pg = V.connect(src_url, write=True)
    spark = V.connect("spark://local", write=True)
    data = seed()

    # 1. the same data on both sides
    for t in ("order_items", "orders", "products", "customers"):
        run(pg, f"DROP TABLE IF EXISTS {t} CASCADE")
    for t, ddl in DDL.items():
        run(pg, ddl)
        cur = pg.cursor()
        cur.executemany(f"INSERT INTO {t} VALUES ({', '.join(['%s'] * len(data[t][0]))})", data[t])
        pg.commit()
    for t in DDL:
        res = C.copy_table(pg, spark, t, "postgres", "spark", replace=True)
        assert res["ok"], res
    for db in ("plain", "shiftproof"):
        run(spark, f"DROP DATABASE IF EXISTS {db} CASCADE")
        run(spark, f"CREATE DATABASE {db}")
        for t in DDL:
            run(spark, f"CREATE TABLE {db}.{t} AS SELECT * FROM default.{t}")

    # 2. every file, in folder order (staging before the marts that read it)
    fs = files()
    views = []
    for f in fs:
        text = f["text"]
        row = {"file": f["path"], "kind": "view", "postgres": None, "plain": {}, "shiftproof": {}}
        res = json.loads(S.convert(text, json.dumps({"source": "postgres", "target": TARGET, "output": "sql"})))
        it = res["items"][0]
        row["name"] = it["name"]
        row["findings"] = [{"code": x["code"], "level": x["level"], "en": x["en"], "pt": x["pt"]}
                           for x in it["findings"] if x["code"] not in ("not_a_view",)]
        if it["kind"] not in ("view", "table"):
            row["kind"] = it["kind"]
            views.append(row)
            continue
        try:
            run(pg, text)
            row["postgres"] = "created"
        except Exception as e:
            pg.rollback()
            row["postgres"] = "failed: " + first_line(e)
            views.append(row)
            continue
        plain_sql = sqlglot.transpile(text, read="postgres", write=TARGET)[0]
        par = json.loads(S.convert(text, json.dumps({"source": "postgres", "target": TARGET, "output": "parity"})))
        pairs = V.parse_checks(par["files"][0]["content"])
        for label, sql in (("plain", plain_sql), ("shiftproof", it["target_sql"])):
            run(spark, f"USE {label}")
            out = row[label]
            out["sql"] = sql
            try:
                run(spark, sql)
            except Exception as e:
                out.update(status="failed", detail="create on Spark: " + first_line(e))
                continue
            r = V.verify(pairs, pg, spark, "postgres", "spark")[0]
            bad = [c for c in r["checks"] if not c["ok"]]
            out.update(status=r["status"], error=r.get("error"),
                       checks=len(r["checks"]), differ=[{"metric": c["metric"], "postgres": str(c["source"]), "spark": str(c["target"])} for c in bad][:6])
        views.append(row)

    flagged = lambda v: any(x["level"] in ("warning", "error") for x in v.get("findings", []))
    summary = {
        "views": sum(1 for v in views if v["kind"] in ("view", "table")),
        "plain_same": sum(1 for v in views if v.get("plain", {}).get("status") == "matched"),
        "shiftproof_same": sum(1 for v in views if v.get("shiftproof", {}).get("status") == "matched"),
        "shiftproof_flagged": sum(1 for v in views if v.get("shiftproof", {}).get("status") not in (None, "matched") and flagged(v)),
        "shiftproof_silent": sum(1 for v in views if v.get("shiftproof", {}).get("status") not in (None, "matched") and not flagged(v)),
        "manual": sum(1 for v in views if v["kind"] not in ("view", "table")),
    }
    cur = pg.cursor()
    cur.execute("SELECT version()")
    pg_version = cur.fetchone()[0].split(",")[0]
    proof = {
        "generated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "engine": S.ENGINE_VERSION, "sqlglot": sqlglot.__version__,
        "source": {"name": "PostgreSQL", "version": pg_version},
        "target": {"name": "Databricks SQL on Apache Spark", "version": "Spark " + spark.s.version},
        "rows": {t: len(v) for t, v in data.items()},
        "summary": summary, "views": views,
        "run": os.environ.get("GITHUB_SERVER_URL", "") and f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
    }
    with open(os.path.join(HERE, "proof.json"), "w", encoding="utf-8") as fh:
        json.dump(proof, fh, ensure_ascii=False, indent=1)
    print(json.dumps(summary))
    for v in views:
        print(f"{v['file']:34} plain={v.get('plain', {}).get('status')!s:10} shiftproof={v.get('shiftproof', {}).get('status')!s:10} "
              f"{[x['code'] for x in v.get('findings', [])]}")
    return 0 if summary["shiftproof_silent"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

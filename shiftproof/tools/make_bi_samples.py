#!/usr/bin/env python3
"""Builds the two samples of the BI page, with made-up data that travels as .csv:

  samples/superstore.twbx          a Tableau workbook, packaged with its text files
  samples/superstore-powerbi.zip   the same report as a Power BI project

  python3 tools/make_bi_samples.py

The workbook itself is tools/superstore.twb. Same input, same bytes out.
"""
import csv
import datetime
import io
import json
import os
import random
import sys
import zipfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "engine"))
import bi  # noqa: E402

STATES = {"East": ["New York", "Pennsylvania", "Ohio", "Massachusetts"], "West": ["California", "Washington", "Oregon", "Arizona"],
          "Central": ["Texas", "Illinois", "Michigan", "Minnesota"], "South": ["Florida", "Georgia", "Virginia", "Tennessee"]}
FIRST = "Alex Sam Robin Jordan Casey Morgan Taylor Jamie Riley Avery Quinn Dana".split()
LAST = "Stone Rivers Woods Fields Lake Marsh Hill Brooks Frost Banks".split()
# category: weight, middle price, margin
CATS = {"Furniture": (3, 420, 0.08), "Office Supplies": (5, 60, 0.18), "Technology": (2, 780, 0.21)}
WEIGHT = {"East": 1.1, "West": 1.3, "Central": 0.8, "South": 0.6}


def table(header, rows):
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return out.getvalue()


def make_data():
    rnd = random.Random(2024)
    people, homes = [], {}
    for i in range(120):
        region = list(STATES)[i % 4]
        cid = f"C-{1001 + i}"
        homes[cid] = region
        people.append([cid, f"{FIRST[i % 12]} {LAST[i // 12]}", ["Consumer", "Corporate", "Home Office"][rnd.choice((0, 0, 0, 1, 1, 2))], rnd.choice(STATES[region])])
    orders, day0 = [], datetime.date(2023, 1, 1)
    ids = list(homes)
    for _ in range(1500):
        day = day0 + datetime.timedelta(days=int(1096 * rnd.random() ** 0.85))
        cid = rnd.choices(ids, [WEIGHT[homes[c]] for c in ids])[0]
        cat = rnd.choices(list(CATS), [c[0] for c in CATS.values()])[0]
        _w, price, margin = CATS[cat]
        qty = rnd.randint(1, 6)
        season = 1.35 if day.month in (11, 12) else 1.0
        sales = round(price * qty * rnd.uniform(0.3, 1.7) * season / 2, 2)
        orders.append((day, cid, homes[cid], cat, sales, round(sales * rnd.gauss(margin, 0.09), 2), qty))
    orders.sort(key=lambda o: o[0])
    return {
        "orders.csv": table(["Order ID", "Order Date", "Customer ID", "Region", "Category", "Sales", "Profit", "Quantity"],
                            [[f"O-{10001 + i}", o[0].isoformat(), *o[1:]] for i, o in enumerate(orders)]),
        "customers.csv": table(["Customer ID", "Customer Name", "Segment", "State"], people),
        "targets.csv": table(["region", "target"], [["East", 250000], ["West", 300000], ["Central", 180000], ["South", 140000]]),
    }


def pack(path, files):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files:
            info = zipfile.ZipInfo(name, (2026, 12, 21, 12, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, text.encode("utf-8"))


if __name__ == "__main__":
    twb = open(os.path.join(ROOT, "tools", "superstore.twb"), encoding="utf-8").read()
    data = make_data()
    files = [("superstore.twb", twb)] + [(f"Data/superstore/{n}", t) for n, t in data.items()]
    pack(os.path.join(ROOT, "samples", "superstore.twbx"), files)
    r = json.loads(bi.convert_bi(json.dumps([{"path": p, "text": t} for p, t in files])))
    pack(os.path.join(ROOT, "samples", "superstore-powerbi.zip"), [("superstore/" + f["path"], f["content"]) for f in r["full_files"]])

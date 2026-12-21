#!/usr/bin/env python3
"""Shiftproof BI on the command line: Tableau <-> Power BI.

  python bicli.py convert report.twb --out out/            Tableau workbook -> Power BI project
  python bicli.py convert MyReport/ --out out/             Power BI project folder -> Tableau workbook
  python bicli.py compare old_export.csv new_export.csv    same numbers in both tools?

Without a Pro key the data model is written (tables, columns, relationships, calculations). With one
(--license or SHIFTPROOF_LICENSE) the pages, charts and dashboards are written too, with the assessment.
Nothing leaves this machine. Needs Python 3.9+ and no other package.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bi  # noqa: E402

TEXT = (".twb", ".tds", ".tmdl", ".bim", ".pbir", ".pbip", ".pbism", ".json")


def _read(path, data=False):
    """A workbook, a packaged workbook, a .zip or a project folder -> [{"path", "text"}]."""
    exts = TEXT + (".csv",) if data else TEXT
    out = []
    low = path.lower()
    if os.path.isdir(path):
        for d, dirs, names in os.walk(path):
            dirs[:] = [x for x in dirs if not x.startswith(".") and x != "StaticResources"]
            for n in sorted(names):
                if n.lower().endswith(exts):
                    p = os.path.join(d, n)
                    out.append({"path": os.path.relpath(p, path).replace(os.sep, "/"), "text": open(p, encoding="utf-8-sig", errors="replace").read()})
    elif low.endswith((".twbx", ".tdsx", ".zip")):
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.lower().endswith(exts) and "StaticResources/" not in n:
                    out.append({"path": n, "text": io.TextIOWrapper(z.open(n), encoding="utf-8-sig", errors="replace").read()})
    elif low.endswith(".pbix"):
        out.append({"path": os.path.basename(path), "text": ""})
    else:
        out.append({"path": os.path.basename(path), "text": open(path, encoding="utf-8-sig", errors="replace").read()})
    return out


def _convert(args):
    try:
        r = json.loads(bi.convert_bi(json.dumps(_read(args.input, args.data)), json.dumps({"lang": args.lang, "database": args.database or ""})))
    except ValueError as e:
        print(f"shiftproof: {e}", file=sys.stderr)
        return 2
    pro = False
    try:
        import license as LIC
        lic = LIC.current(args.license)
        pro = bool(lic["ok"])
    except Exception:           # the licence module is optional here: without it the free part still works
        pass
    files = r["full_files"] if pro else r["model_files"]
    if pro:
        files = files + [{"path": "shiftproof_assessment.md", "content": r["report"][args.lang]}]
    for f in files:
        p = os.path.join(args.out, f["path"])
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(f["content"])
    s, ex = r["summary"], r["executive"][args.lang]
    print(ex["headline"])
    print(ex["why"])
    print(f"shiftproof: {len(files)} file(s) written to {args.out}" + ("" if pro else " (data model only; charts, dashboards and the full assessment are part of Pro)"), file=sys.stderr)
    return 1 if args.strict and s["manual"] else 0


def _compare(args):
    a = open(args.a, encoding="utf-8-sig", errors="replace").read()
    b = open(args.b, encoding="utf-8-sig", errors="replace").read()
    r = json.loads(bi.compare_exports(a, b, json.dumps({"tolerance": args.tolerance})))
    if not r["ok"]:
        print(f"shiftproof: {r['error']}", file=sys.stderr)
        return 2
    for t in r["totals"]:
        print(f"{'same     ' if t['same'] else 'DIFFERENT'}  {t['a_name']}: {t['a']:g} / {t['b']:g}")
    for d in r["diffs"][:50]:
        print(f"  {' · '.join(d['key'])}  {d['column']}: {d['a']} / {d['b']}")
    if r["n_only_a"] or r["n_only_b"]:
        print(f"  rows only in the first file: {r['n_only_a']}, only in the second: {r['n_only_b']}")
    print("Same numbers." if r["same"] else "The two files do not match.")
    return 0 if r["same"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bicli.py", description="Shiftproof BI: Tableau <-> Power BI, on this machine.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("convert", help="convert a Tableau workbook to a Power BI project, or a Power BI project to a Tableau workbook")
    p.add_argument("input", help=".twb, .twbx, a Power BI project folder (.pbip) or a .zip of one")
    p.add_argument("--out", default="shiftproof_bi_out", help="folder to write to")
    p.add_argument("--data", action="store_true", help="also carry the .csv files the report reads (off by default: the data is not read)")
    p.add_argument("--lang", default="en", choices=["en", "pt"])
    p.add_argument("--database", default=None, choices=["tsql", "postgres", "mysql", "oracle", "snowflake", "bigquery", "redshift", "databricks", "teradata"],
                   help="the database moves too: point the connections at it and convert custom SQL with the SQL engine")
    p.add_argument("--license", default=None, help="Shiftproof Pro key (or set SHIFTPROOF_LICENSE)")
    p.add_argument("--strict", action="store_true", help="exit 1 when something has to be rebuilt by a person")
    p.set_defaults(fn=_convert)
    p = sub.add_parser("compare", help="compare two CSV exports of the same chart or table, one from each tool")
    p.add_argument("a")
    p.add_argument("b")
    p.add_argument("--tolerance", type=float, default=0.005)
    p.set_defaults(fn=_compare)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

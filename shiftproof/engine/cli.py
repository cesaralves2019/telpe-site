"""Shiftproof command line: convert, check and write parity checks from a terminal or CI.

    pip install sqlglot==30.40.0
    python shiftproof/engine/cli.py convert --from athena --to spark --output glue views/*.sql --out build/
    python shiftproof/engine/cli.py check   --from athena --to spark views/ --fail-on warning
    python shiftproof/engine/cli.py report  --from snowflake --to databricks models/ > report.md
    python shiftproof/engine/cli.py assess  --from teradata --to snowflake bteq/ --csv inventory.csv
    python shiftproof/engine/cli.py convert --from cobol --to oracle src/*.cbl --out migrated/
    python shiftproof/engine/cli.py verify  --from athena --to databricks views/ \
        --source-url "athena://eu-west-1/?s3_staging_dir=s3://bucket/tmp/" \
        --target-url 'databricks://${DATABRICKS_TOKEN}@host/sql/1.0/warehouses/ID'

Exit codes: 0 ok, 1 findings at or above --fail-on (verify: something differs or could not run), 2 usage or input error.
No limits here: the free 3-statement limit only applies to the web page.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shiftproof  # noqa: E402

LEVELS = ["info", "fixed", "warning", "error"]
FREE_VERIFY = 3  # objects compared without a Pro key


EXT = {shiftproof.PYSPARK: (".py",), "cobol": (".cbl", ".cob", ".cpy", ".pco", ".sqb", ".CBL", ".COB"),
       "abap": (".abap", ".asddls", ".ddls", ".acds", ".tabl.xml", ".dtel.xml", ".astabldt")}


def _collect(paths, source):
    ext = EXT.get(source, (".sql", ".bteq", ".btq", ".ddl", ".prc", ".pks", ".pkb"))
    files = []
    for p in paths:
        if p == "-":
            files.append(("<stdin>", sys.stdin.read()))
            continue
        matches = glob.glob(p, recursive=True) or [p]
        for m in matches:
            if os.path.isdir(m):
                for root, _, names in os.walk(m):
                    for n in sorted(names):
                        if n.endswith(ext):
                            fp = os.path.join(root, n)
                            files.append((fp, open(fp, encoding="utf-8").read()))
            elif os.path.isfile(m):
                files.append((m, open(m, encoding="utf-8").read()))
            else:
                raise SystemExit(f"shiftproof: no such file or folder: {m}")
    if not files:
        raise SystemExit("shiftproof: no input files")
    return files


def _run(files, args, output=None, filename=None):
    context = ""
    if args.source == "abap":
        # Dictionary files (abapGit .tabl.xml / .dtel.xml, a DD03L export) are context, not code
        ctx = [(p, t) for p, t in files if p.lower().endswith((".xml", ".csv"))]
        files = [(p, t) for p, t in files if (p, t) not in ctx]
        context = "\n".join(t for _, t in ctx) + "\n" + "\n".join(open(f, encoding="utf-8").read() for f in getattr(args, "sap_context", None) or [])
        text = "\n".join(f"*@@shiftproof-file {p}\n{t}" for p, t in files)
    elif args.source in (shiftproof.PYSPARK, "cobol"):
        text = "\n\n".join(t for _, t in files)
    else:
        text = "\n\n".join(t.strip().rstrip(";") + ";" for _, t in files)
    opts = {"source": args.source, "target": args.target, "output": output or getattr(args, "output", None),
            "mode": getattr(args, "mode", "materialize"), "target_db": getattr(args, "target_db", ""),
            "s3_path": getattr(args, "s3_path", ""), "lang": getattr(args, "lang", "en"),
            "filename": filename or "", "sap_context": context, "sap_client": getattr(args, "sap_client", "") or ""}
    return json.loads(shiftproof.convert(text, json.dumps(opts)))


def _worst(result):
    levels = [f["level"] for it in result["items"] for f in it["findings"]] + [f["level"] for f in result["batch_findings"]]
    return max((LEVELS.index(lv) for lv in levels), default=-1)


DBT_SKIP = {"target", "dbt_packages", "logs", "node_modules", ".git", ".venv", "venv", "__pycache__"}


def _dbt(args):
    if not os.path.isfile(os.path.join(args.project, "dbt_project.yml")):
        print(f"shiftproof: no dbt_project.yml in {args.project}", file=sys.stderr)
        return 2
    files = []
    for root, dirs, names in os.walk(args.project):
        dirs[:] = sorted(d for d in dirs if d not in DBT_SKIP and not d.startswith("."))
        for n in sorted(names):
            fp = os.path.join(root, n)
            try:
                text = open(fp, encoding="utf-8").read()
            except (UnicodeDecodeError, OSError):
                continue                      # binary files are not part of what dbt reads
            files.append({"path": os.path.relpath(fp, args.project).replace(os.sep, "/"), "text": text})
    r = json.loads(shiftproof.convert_dbt(json.dumps(files), json.dumps({"source": args.source, "target": args.target, "lang": args.lang})))
    for f in r["files"]:
        rel = f["path"][len("converted/"):] if f["path"].startswith("converted/") else f["path"]
        dest = os.path.join(args.out, rel)
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(f["content"])
    report = next(f["content"] for f in r["files"] if f["path"] == "shiftproof_report.md")
    print(report)
    print(f"shiftproof: converted project written to {args.out}", file=sys.stderr)
    return 0


def _copy(args):
    import copydata as C
    import license as LIC
    import verify as V
    lic = LIC.current(args.license)
    if not lic["ok"]:
        print("shiftproof: copying data is part of Shiftproof Pro. Set SHIFTPROOF_LICENSE to your key "
              f"({LIC.why(lic)}).", file=sys.stderr)
        return 2
    if os.path.isfile(args.tables):
        tables = [ln.strip() for ln in open(args.tables, encoding="utf-8") if ln.strip() and not ln.startswith("#")]
    else:
        tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    if not tables:
        print("shiftproof: no tables to copy", file=sys.stderr)
        return 2
    if args.kit:
        kit = json.loads(shiftproof.copy_kit(json.dumps(tables), json.dumps({"source": args.source, "target": args.target,
                                                                              "stage": args.stage, "lang": args.lang})))
        for f in kit["files"]:
            dest = os.path.join(args.kit, f["path"][len("copy/"):])
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            with open(dest, "w", encoding="utf-8") as fh:
                fh.write(f["content"])
            print(dest)
        return 0
    if not (args.source_url and args.target_url):
        print("shiftproof: give --source-url and --target-url (or --kit DIR to only write the scripts)", file=sys.stderr)
        return 2
    sname = shiftproof.LEGACY.get(args.source) or shiftproof.DIALECTS.get(args.source, "PySpark")
    tname = shiftproof._name(args.target)
    try:
        print(f"shiftproof: from {sname} at {V.redact(args.source_url)}", file=sys.stderr)
        src = V.connect(args.source_url, write=False)
        print(f"shiftproof: to {tname} at {V.redact(args.target_url)}", file=sys.stderr)
        dst = V.connect(args.target_url, write=True)
    except V.VerifyError as e:
        print(f"shiftproof: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"shiftproof: could not connect: {str(e).splitlines()[0][:300]}", file=sys.stderr)
        return 2
    results = []
    for t in tables:
        r = C.copy_table(src, dst, t, V.dialect_of(args.source), V.dialect_of(args.target), replace=args.replace,
                         progress=lambda tb, n: print(f"  {tb}: {n} rows", file=sys.stderr))
        print(f"  {'ok  ' if r['ok'] else 'FAIL'}  {t}", file=sys.stderr)
        results.append(r)
    print(C.markdown(results, sname, tname, args.lang))
    return 0 if all(r["ok"] for r in results) else 1


def _pr(args):
    import license as LIC
    import prcomment
    lic = LIC.current(args.license)
    files = _collect(args.paths, args.source)
    r = _run(files, args, output="sql")
    base = None
    if args.baseline and os.path.exists(args.baseline):
        with open(args.baseline, encoding="utf-8") as fh:
            base = json.load(fh)
    ver = None
    if args.verify_json and os.path.exists(args.verify_json):
        with open(args.verify_json, encoding="utf-8") as fh:
            ver = json.load(fh)
    md = prcomment.comment(r, base, ver, lang=args.lang, pro=lic["ok"], files=[p for p, _ in files])
    if args.out == "-":
        print(md)
    else:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(md)
    return 0


def _verify(args):
    import verify as V
    # a shiftproof_checks.sql is used as written; anything else is SQL to build the checks from
    pairs = []
    rest = []
    for p in args.paths:
        if os.path.isfile(p) and "-- ==== " in open(p, encoding="utf-8").read():
            pairs += V.parse_checks(open(p, encoding="utf-8").read())
        else:
            rest.append(p)
    hashes = {}
    if rest:
        files = _collect(rest, args.source)
        r = _run(files, args, output="parity")
        pairs += V.parse_checks(r["files"][0]["content"] if r["files"] else "")
        hashes = {it["name"]: V.sql_hash(it["source"]) for it in _run(files, args, output="sql")["items"]}
    if not pairs:
        print("shiftproof: no queries to compare (views and SELECTs are compared; INSERT/UPDATE are not)", file=sys.stderr)
        return 2
    import license as LIC
    lic = LIC.current(args.license)
    skipped = []
    if not lic["ok"]:
        if lic["reason"] != "none":
            print(f"shiftproof: Pro is off ({LIC.why(lic)}); running the free version", file=sys.stderr)
        pairs, skipped = pairs[:FREE_VERIFY], pairs[FREE_VERIFY:]
    sname = shiftproof.LEGACY.get(args.source) or shiftproof.DIALECTS.get(args.source, "PySpark")
    tname = shiftproof._name(args.target)
    try:
        print(f"shiftproof: {sname} at {V.redact(args.source_url)}", file=sys.stderr)
        src = V.connect(args.source_url)
        print(f"shiftproof: {tname} at {V.redact(args.target_url)}", file=sys.stderr)
        dst = V.connect(args.target_url)
    except V.VerifyError as e:
        print(f"shiftproof: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"shiftproof: could not connect: {str(e).splitlines()[0][:300]}", file=sys.stderr)
        return 2
    mark = {"matched": "ok  ", "mismatched": "DIFF", "failed": "FAIL"}
    results = V.verify(pairs, src, dst, V.dialect_of(args.source), V.dialect_of(args.target), values=not args.no_values, rows=0 if args.no_values else args.sample_rows, show=args.show_values,
                       progress=lambda r: print(f"  {mark[r['status']]}  {r['name']}", file=sys.stderr))
    md = V.markdown(results, sname, tname, args.lang)
    if skipped:
        md += "\n" + V.WORDS["pt" if args.lang == "pt" else "en"]["free"].format(n=len(skipped), names=", ".join(p["name"] for p in skipped[:10])) + "\n"
    print(md)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(md + "\n")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=2, ensure_ascii=False, default=str)
    if args.baseline:
        prev = None
        if os.path.exists(args.baseline):
            with open(args.baseline, encoding="utf-8") as fh:
                prev = json.load(fh)
        with open(args.baseline, "w", encoding="utf-8") as fh:
            json.dump(V.baseline(results, prev, args.source, args.target, hashes), fh, indent=2, ensure_ascii=False)
            fh.write("\n")
    return 0 if all(r["status"] == "matched" for r in results) else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="shiftproof", description="Move SQL between data engines and compare the answers with fingerprints.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    engines = sorted(shiftproof.DIALECTS) + [shiftproof.PYSPARK] + sorted(shiftproof.LEGACY) + sorted(shiftproof.SAP)

    def common(p):
        p.add_argument("paths", nargs="+", help="files, folders or globs ('-' for stdin)")
        p.add_argument("--from", dest="source", required=True, choices=engines)
        p.add_argument("--to", dest="target", required=True, choices=sorted(shiftproof.DIALECTS) + sorted(shiftproof.TARGETS_EXTRA))
        p.add_argument("--lang", default="en", choices=["en", "pt"])
        p.add_argument("--sap-context", action="append", help="SAP source: ABAP Dictionary definitions (define table, DD03L export, abapGit .tabl.xml)")
        p.add_argument("--sap-client", default="", help="SAP source: the client (MANDT) to add where ABAP filters by it implicitly")

    p = sub.add_parser("convert", help="write the converted output files")
    common(p)
    p.add_argument("--output", default=None, choices=sorted(shiftproof.OUTPUTS), help="default: the first output for the target")
    p.add_argument("--out", default="shiftproof_out", help="folder to write into")
    p.add_argument("--mode", default="materialize", choices=["materialize", "tempviews"])
    p.add_argument("--target-db", default="")
    p.add_argument("--s3-path", default="")
    p.add_argument("--checks", action="store_true", help="also write the parity checks")

    p = sub.add_parser("check", help="print the report and fail on findings (for CI)")
    common(p)
    p.add_argument("--fail-on", default="error", choices=["error", "warning", "never"])
    p.add_argument("--json", action="store_true", help="print the full result as JSON")

    p = sub.add_parser("report", help="print the report as Markdown")
    common(p)

    p = sub.add_parser("assess", help="print the migration assessment (inventory, readiness, effort)")
    common(p)
    p.add_argument("--csv", default=None, help="also write the per-statement inventory as CSV")

    p = sub.add_parser("dbt", help="convert a whole dbt project: models and macros, Jinja kept, other files copied")
    p.add_argument("project", help="the folder with dbt_project.yml")
    p.add_argument("--from", dest="source", required=True, choices=engines)
    p.add_argument("--to", dest="target", required=True, choices=sorted(shiftproof.DIALECTS))
    p.add_argument("--out", default="shiftproof_dbt", help="folder to write the converted project into")
    p.add_argument("--lang", default="en", choices=["en", "pt"])

    p = sub.add_parser("copy", help="copy the tables the code reads to the new database (Pro), or write the copy kit")
    p.add_argument("--from", dest="source", required=True, choices=engines)
    p.add_argument("--to", dest="target", required=True, choices=sorted(shiftproof.DIALECTS))
    p.add_argument("--tables", required=True, help="a file with one table per line (copy/tables.txt) or a comma list")
    p.add_argument("--source-url", default=None, help="connection to the old database (see verify)")
    p.add_argument("--target-url", default=None, help="connection to the new database")
    p.add_argument("--replace", action="store_true", help="drop and create each table on the new database")
    p.add_argument("--kit", default=None, metavar="DIR", help="only write the copy kit (native unload/load SQL) into DIR")
    p.add_argument("--stage", default=None, help="cloud folder for the native route, e.g. s3://bucket/shiftproof/ or @stage")
    p.add_argument("--license", default=None, help="Shiftproof Pro key (or set SHIFTPROOF_LICENSE)")
    p.add_argument("--lang", default="en", choices=["en", "pt"])

    p = sub.add_parser("pr", help="write the pull request comment: conversion report plus what is already verified (Pro)")
    common(p)
    p.add_argument("--baseline", default="shiftproof_verified.json", help="the verified list kept by verify")
    p.add_argument("--verify-json", default=None, help="results of a verify run in this pull request (its --json)")
    p.add_argument("--out", default="-", help="file to write the comment into ('-' = print)")
    p.add_argument("--license", default=None, help="Shiftproof Pro key (or set SHIFTPROOF_LICENSE)")

    p = sub.add_parser("verify", help="run the parity checks on both databases and report what matched")
    common(p)
    p.add_argument("--source-url", required=True, help="connection to the old engine, e.g. postgres://user:${PGPASSWORD}@host/db")
    p.add_argument("--target-url", required=True, help="connection to the new engine")
    p.add_argument("--baseline", default="shiftproof_verified.json", help="file that keeps the list of objects already verified ('' to skip)")
    p.add_argument("--json", default=None, help="also write every number as JSON")
    p.add_argument("--no-values", action="store_true", help="only the fingerprint counts: no sums, no first and last values, no sample rows")
    p.add_argument("--sample-rows", type=int, default=20, metavar="N", help="compare the rows of the N first and N last keys of each object (default 20, 0 to skip)")
    p.add_argument("--show-values", action="store_true", help="print the content of text columns that differ (off: it can be personal data)")
    p.add_argument("--license", default=None, help="Shiftproof Pro key (or set SHIFTPROOF_LICENSE); without one, the first 3 objects are compared")

    p = sub.add_parser("engines", help="list engines and outputs")

    args = ap.parse_args(argv)
    if args.cmd == "engines":
        for k, v in shiftproof.DIALECTS.items():
            print(f"{k:<11} {v:<17} outputs: {', '.join(shiftproof.outputs_for(k))}")
        print(f"{shiftproof.PYSPARK:<11} {'PySpark':<17} source: Spark SQL in a .py / Glue job; target: DataFrame API, outputs: {', '.join(shiftproof.outputs_for(shiftproof.PYSPARK))}")
        for k, v in shiftproof.LEGACY.items():
            print(f"{k:<11} {v:<17} (source only)")
        return 0

    if args.cmd == "verify":
        return _verify(args)
    if args.cmd == "dbt":
        return _dbt(args)
    if args.cmd == "copy":
        return _copy(args)
    if args.cmd == "pr":
        return _pr(args)

    files = _collect(args.paths, args.source)

    if args.cmd == "assess":
        r = _run(files, args, output="assessment")
        print(r["files"][0]["content"])
        if args.csv:
            with open(args.csv, "w", encoding="utf-8") as fh:
                fh.write(r["files"][1]["content"])
        return 0

    if args.cmd == "convert" and args.source == "cobol":
        # one program at a time: the converted SQL goes back into each file
        os.makedirs(args.out, exist_ok=True)
        worst = 0
        for path, text in files:
            r = _run([(path, text)], args, output="cobol", filename=os.path.basename(path) if path != "<stdin>" else "program.cbl")
            for f in r["files"]:
                dest = os.path.join(args.out, f["path"])
                with open(dest, "w", encoding="utf-8") as fh:
                    fh.write(f["content"])
                print(dest)
            rep = os.path.join(args.out, os.path.splitext(r["files"][0]["path"] if r["files"] else "program")[0] + "_report.md")
            with open(rep, "w", encoding="utf-8") as fh:
                fh.write(shiftproof.report_markdown(r, args.lang))
            print(rep)
            worst = max(worst, 0 if r["files"] else 2)
        return worst

    if args.cmd == "convert":
        r = _run(files, args)
        os.makedirs(args.out, exist_ok=True)
        written = []
        outs = [r]
        if args.checks and r["output"] != "parity":
            outs.append(_run(files, args, output="parity"))
        for res in outs:
            for f in res["files"]:
                dest = os.path.join(args.out, f["path"])
                os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
                with open(dest, "w", encoding="utf-8") as fh:
                    fh.write(f["content"])
                written.append(dest)
        with open(os.path.join(args.out, "shiftproof_report.md"), "w", encoding="utf-8") as fh:
            fh.write(shiftproof.report_markdown(r, args.lang))
        written.append(os.path.join(args.out, "shiftproof_report.md"))
        for w in written:
            print(w)
        return 2 if r["counts"]["error"] and not any(it["kind"] != "error" for it in r["items"]) else 0

    r = _run(files, args, output="sql")
    if args.cmd == "report":
        print(shiftproof.report_markdown(r, args.lang))
        return 0
    if args.json:
        print(json.dumps(r, indent=2, ensure_ascii=False))
    else:
        print(shiftproof.report_markdown(r, args.lang))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(shiftproof.report_markdown(r, args.lang) + "\n")
    if args.fail_on == "never":
        return 0
    return 1 if _worst(r) >= LEVELS.index(args.fail_on) else 0


if __name__ == "__main__":
    sys.exit(main())

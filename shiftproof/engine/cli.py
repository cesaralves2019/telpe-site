"""Shiftproof command line: convert, check and write parity checks from a terminal or CI.

    pip install sqlglot==30.40.0
    python shiftproof/engine/cli.py convert --from athena --to spark --output glue views/*.sql --out build/
    python shiftproof/engine/cli.py check   --from athena --to spark views/ --fail-on warning
    python shiftproof/engine/cli.py report  --from snowflake --to databricks models/ > report.md
    python shiftproof/engine/cli.py assess  --from teradata --to snowflake bteq/ --csv inventory.csv
    python shiftproof/engine/cli.py convert --from cobol --to oracle src/*.cbl --out migrated/

Exit codes: 0 ok, 1 findings at or above --fail-on, 2 usage or input error.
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


EXT = {shiftproof.PYSPARK: (".py",), "cobol": (".cbl", ".cob", ".cpy", ".pco", ".sqb", ".CBL", ".COB")}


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
    if args.source in (shiftproof.PYSPARK, "cobol"):
        text = "\n\n".join(t for _, t in files)
    else:
        text = "\n\n".join(t.strip().rstrip(";") + ";" for _, t in files)
    opts = {"source": args.source, "target": args.target, "output": output or getattr(args, "output", None),
            "mode": getattr(args, "mode", "materialize"), "target_db": getattr(args, "target_db", ""),
            "s3_path": getattr(args, "s3_path", ""), "lang": getattr(args, "lang", "en"),
            "filename": filename or ""}
    return json.loads(shiftproof.convert(text, json.dumps(opts)))


def _worst(result):
    levels = [f["level"] for it in result["items"] for f in it["findings"]] + [f["level"] for f in result["batch_findings"]]
    return max((LEVELS.index(lv) for lv in levels), default=-1)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="shiftproof", description="Move SQL between data engines and prove it returns the same answer.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    engines = sorted(shiftproof.DIALECTS) + [shiftproof.PYSPARK] + sorted(shiftproof.LEGACY)

    def common(p):
        p.add_argument("paths", nargs="+", help="files, folders or globs ('-' for stdin)")
        p.add_argument("--from", dest="source", required=True, choices=engines)
        p.add_argument("--to", dest="target", required=True, choices=sorted(shiftproof.DIALECTS))
        p.add_argument("--lang", default="en", choices=["en", "pt"])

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

    p = sub.add_parser("engines", help="list engines and outputs")

    args = ap.parse_args(argv)
    if args.cmd == "engines":
        for k, v in shiftproof.DIALECTS.items():
            print(f"{k:<11} {v:<17} outputs: {', '.join(shiftproof.outputs_for(k))}")
        print(f"{shiftproof.PYSPARK:<11} {'PySpark / Glue .py':<17} (source only)")
        for k, v in shiftproof.LEGACY.items():
            print(f"{k:<11} {v:<17} (source only)")
        return 0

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

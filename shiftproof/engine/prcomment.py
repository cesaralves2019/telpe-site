"""The pull request comment (Pro): what the change converts to, what still needs a look, and which objects
already matched on both databases. One comment per pull request, updated on every push (MARK finds it)."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shiftproof  # noqa: E402
import verify as V  # noqa: E402

MARK = "<!-- shiftproof:pr -->"

W = {
    "en": {"head": "Shiftproof", "files": "{f} changed file(s), {n} object(s)", "obj": "Object", "conv": "Conversion",
           "par": "Parity", "ok": "converts as is", "unverified": "converts, not verified on this route", "fixed": "{n} fixed automatically", "check": "{n} to check",
           "error": "{n} error(s)", "proc": "procedure: by hand", "ver": "verified {d}", "stale": "changed since it was verified on {d}",
           "now_ok": "matched in this run", "now_bad": "DIFFERENT in this run", "now_fail": "could not run", "none": "not verified yet",
           "total": "Project-wide: {v} object(s) verified on both databases so far.", "details": "What to look at",
           "next": "Run `cli.py verify` with your two connections (or set `source-url` and `target-url` in the action) to compare the rest.",
           "pro": "Pull request comments are part of Shiftproof Pro: add your key as the `license` input of the action.",
           "foot": "Made by [Shiftproof](https://telpe.ai/shiftproof/) on the CI runner. Your SQL and data were not sent anywhere."},
    "pt": {"head": "Shiftproof", "files": "{f} arquivo(s) alterado(s), {n} objeto(s)", "obj": "Objeto", "conv": "Conversão",
           "par": "Paridade", "ok": "converte como está", "unverified": "converte, não verificado nesta rota", "fixed": "{n} corrigido(s) sozinho", "check": "{n} para conferir",
           "error": "{n} erro(s)", "proc": "procedure: à mão", "ver": "conferido em {d}", "stale": "mudou depois de conferido em {d}",
           "now_ok": "bateu nesta execução", "now_bad": "DIFERENTE nesta execução", "now_fail": "não rodou", "none": "ainda não conferido",
           "total": "No projeto: {v} objeto(s) já conferido(s) nos dois bancos.", "details": "O que olhar",
           "next": "Rode o `cli.py verify` com as duas conexões (ou preencha `source-url` e `target-url` na action) para comparar o resto.",
           "pro": "Comentários em pull request fazem parte do Shiftproof Pro: coloque sua chave no campo `license` da action.",
           "foot": "Feito pelo [Shiftproof](https://telpe.ai/shiftproof/) no runner de CI. Seu SQL e seus dados não foram enviados a lugar nenhum."},
}


def _conv(it, w):
    if it["kind"] == "procedure":
        return "🛠️ " + w["proc"]
    lv = [f["level"] for f in it["findings"]]
    if "error" in lv or it["kind"] == "error":
        return "❌ " + w["error"].format(n=max(1, lv.count("error")))
    if "warning" in lv:
        return "🟠 " + w["check"].format(n=lv.count("warning"))
    if it.get("unverified"):
        return "⚪ " + w["unverified"]
    if "fixed" in lv:
        return "🟢 " + w["fixed"].format(n=lv.count("fixed"))
    return "✅ " + w["ok"]


def comment(result, base=None, verified_now=None, lang="en", pro=True, files=()):
    w = W["pt" if lang == "pt" else "en"]
    sname = shiftproof.LEGACY.get(result["source"]) or shiftproof.DIALECTS.get(result["source"], result["source"])
    tname = shiftproof._name(result["target"])
    L = [MARK, f"### {w['head']}: {sname} → {tname}", ""]
    if not pro:
        return "\n".join(L + [w["pro"], ""])
    objs = (base or {}).get("objects", {})
    now = {r["name"]: r for r in (verified_now or [])}
    items = result["items"]
    L += [w["files"].format(f=len(files), n=len(items)), "", f"| {w['obj']} | {w['conv']} | {w['par']} |", "|---|---|---|"]
    for it in items:
        name = it["name"]
        if name in now:
            st = now[name]["status"]
            par = {"matched": "✅ " + w["now_ok"], "mismatched": "❌ " + w["now_bad"], "failed": "⚠️ " + w["now_fail"]}[st]
        elif name in objs:
            o = objs[name]
            d = (o.get("verified_at") or "")[:10]
            changed = o.get("sql") and o["sql"] != V.sql_hash(it["source"])
            par = ("⚠️ " + w["stale"].format(d=d)) if changed else ("✅ " + w["ver"].format(d=d))
        else:
            par = "➖ " + w["none"]
        L.append(f"| `{name}` | {_conv(it, w)} | {par} |")
    total = len(set(objs) | {n for n, r in now.items() if r["status"] == "matched"})
    L += ["", w["total"].format(v=total)]
    if any(it["findings"] for it in items) or result["batch_findings"]:
        rep = shiftproof.report_markdown(result, "pt" if lang == "pt" else "en")
        L += ["", f"<details><summary>{w['details']}</summary>", "", rep, "</details>"]
    if not now:
        L += ["", w["next"]]
    L += ["", f"<sub>{w['foot']}</sub>", ""]
    return "\n".join(L)

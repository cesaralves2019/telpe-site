"""Shiftproof BI: Tableau <-> Power BI.

  convert_bi(files_json, options_json) -> JSON
      files: [{"path", "text"}] holding one Tableau workbook (.twb, or the .twb taken out of a .twbx) or one
      Power BI project (the .pbip folder: TMDL or model.bim, PBIR or report.json).
      The direction follows the files. The result has the converted data model (free), the rebuilt sheets,
      pages and dashboards (Pro), and the assessment: every calculation and visual marked
      auto / review / manual with the reason.

  compare_exports(a_csv, b_csv, options_json) -> JSON
      Two exports of the same visual (one from each tool) compared number by number.

Honest by design: what cannot be translated faithfully is never guessed. It is written as an empty
calculation that keeps the report valid, listed as manual, with the original formula beside it.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import biformula as bf  # noqa: E402
import biread  # noqa: E402
import biwrite  # noqa: E402

VERSION = "1.0"
LV = {"auto": 0, "review": 1, "manual": 2}
worst = lambda levels: max(list(levels) or ["auto"], key=lambda l: LV[l])


def _uniq(name, used, suffix=None):
    base = name
    if name.lower() in used and suffix:
        name = f"{base} ({suffix})"
    k = 2
    while name.lower() in used:
        name = f"{base} {k}"
        k += 1
    used.add(name.lower())
    return name


AGG_LABEL = {"sum": "Sum of", "avg": "Average of", "count": "Count of", "countd": "Distinct count of", "min": "Min of", "max": "Max of",
             "median": "Median of", "stdev": "Std dev of", "var": "Variance of"}
AGG_DAX = {"sum": "SUM", "avg": "AVERAGE", "count": "COUNT", "countd": "DISTINCTCOUNT", "min": "MIN", "max": "MAX", "median": "MEDIAN",
           "stdev": "STDEV.S", "var": "VAR.S"}
DATE_DAX = {"year": ("Year", "YEAR({c})"), "quarter": ("Quarter", "\"Q\" & QUARTER({c})"), "month": ("Month", "MONTH({c})"), "day": ("Day", "DAY({c})"),
            "week": ("Week", "WEEKNUM({c})"), "weekday": ("Weekday", "WEEKDAY({c}, 1)"), "hour": ("Hour", "HOUR({c})"),
            "tyear": ("Year start", "DATE(YEAR({c}), 1, 1)"), "tquarter": ("Quarter start", "DATE(YEAR({c}), (QUARTER({c}) - 1) * 3 + 1, 1)"),
            "tmonth": ("Month start", "DATE(YEAR({c}), MONTH({c}), 1)"), "tweek": ("Week start", "{c} - WEEKDAY({c}, 1) + 1")}
T_FORMAT = [(r"^p", "0.0%"), (r"^c", "#,0.00"), (r"^n", "#,0.00"), (r"^\*?0+$", "0")]


def _pretty(formula, names):
    """Internal names ([Calculation_123]) replaced by the names people see."""
    def sub(m):
        nm = m.group(1).replace("]]", "]")
        return "[" + names.get(nm, nm) + "]"
    return re.sub(r"\[((?:[^\]]|\]\])*)\]", sub, formula or "")


def _tnum(v):
    try:
        x = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    return int(x) if x == int(x) and abs(x) < 1e15 else x


def _whatif_series(p):
    """The DAX table a what-if parameter picks from: GENERATESERIES for a Tableau range with both ends,
    DATATABLE for a list. None when Tableau lets people type any value."""
    if p.get("list"):
        vals = [bf.tableau_to_dax(v or '""', {}, "")["dax"] for v in p["list"]]
        typ = {"integer": "INTEGER", "real": "DOUBLE", "date": "DATETIME", "datetime": "DATETIME", "boolean": "BOOLEAN"}.get(p["type"], "STRING")
        if typ == "DATETIME":
            return None
        return f'DATATABLE("Value", {typ}, {{' + ", ".join("{" + v + "}" for v in vals) + "})"
    rg = p.get("range") or {}
    lo, hi = _tnum(rg.get("min")), _tnum(rg.get("max"))
    if p["type"] not in ("integer", "real") or lo is None or hi is None or hi < lo:
        return None
    step = _tnum(rg.get("granularity")) or (1 if p["type"] == "integer" or (hi - lo) >= 10 else (hi - lo) / 20)
    if (hi - lo) / step > 10000:
        return None
    return f"GENERATESERIES({lo}, {hi}, {step})"


def _param_format(p):
    f = p.get("format") or ""
    for pat, out in T_FORMAT:
        if re.match(pat, f):
            return out
    return ""


def _param_slicer(it, fmap):
    """The slicer field for a dashboard's parameter control, when the parameter became a what-if parameter."""
    m = biread._REF.fullmatch((it.get("ref") or "").strip())
    info = fmap.get(("Parameters", m.group(2).replace("]]", "]"))) if m and m.group(1) == "Parameters" else None
    if not info or not info.get("whatif"):
        return None
    return {"table": info["ptable"], "name": info["pcol"]}


_MEMBEROF = re.compile(r'\s*ISMEMBEROF\s*\(\s*"((?:[^"]|"")*)"\s*\)\s*$', re.I)


def _tableau_rls(model, fmap, notes):
    """Tableau user filters -> Power BI roles. A rule "ISMEMBEROF('group')" becomes a role named after the group
    (Power BI gives rows by role membership); rules about one user (USERNAME() = ...) go into one role that
    checks the sign-in. Returns [{name, perms: [(table, dax)], members: [...] }]."""
    roles = []
    for uf in model.get("rls", []):
        info = fmap.get((uf["ds"], uf["rules"][0]["level"]))
        if not info or info["kind"] != "column":
            notes.append(biread.F("manual", "security", f"User filter '{uf['name']}' is row-level security on a field that is not a plain column. Rebuild it as a role in Power BI and test the row counts per person.",
                                  f"O filtro de usuário '{uf['name']}' é segurança por linha num campo que não é uma coluna simples. Refaça como papel no Power BI e teste a contagem de linhas por pessoa.", uf["name"]))
            continue
        col = bf.q_dax_table(info["table"]) + bf.q_dax_col(info["out"])
        lit = lambda m: bf.tableau_to_dax(m or '""', {}, info["table"])["dax"]
        which = lambda r: "TRUE()" if r["members"] is None else (f"{col} = {lit(r['members'][0])}" if len(r["members"]) == 1 else
                                                                 f"{col} IN {{{', '.join(lit(m) for m in r['members'])}}}")
        groups, people, odd = {}, [], []
        for r in uf["rules"]:
            g = _MEMBEROF.match(r["who"])
            if g:
                groups.setdefault(g.group(1).replace('""', '"'), []).append(which(r))
                continue
            who = bf.tableau_to_dax(r["who"], {}, info["table"])
            if who["level"] == "manual" or not re.fullmatch(r"\s*USERNAME\s*\(\s*\)\s*=\s*\"(?:[^\"]|\"\")*\"\s*", r["who"], re.I):
                odd.append(r["who"])
            else:
                people.append(f"({who['dax']}) && ({which(r)})")
        if odd:
            notes.append(biread.F("manual", "security", f"User filter '{uf['name']}' has rules Power BI cannot take as they are ({'; '.join(odd[:3])}). Rebuild it as a role in Power BI and test the row counts per person.",
                                  f"O filtro de usuário '{uf['name']}' tem regras que o Power BI não aceita como estão ({'; '.join(odd[:3])}). Refaça como papel no Power BI e teste a contagem de linhas por pessoa.", uf["name"]))
            continue
        for gname, conds in groups.items():
            roles.append({"name": gname, "perms": [(info["table"], " || ".join(conds) if len(conds) > 1 else conds[0])], "from": uf["name"]})
        if people:
            roles.append({"name": uf["name"], "perms": [(info["table"], "\n|| ".join(people))], "from": uf["name"]})
        made = list(groups) + ([uf["name"]] if people else [])
        notes.append(biread.F("review", "security", f"User filter '{uf['name']}' became the Power BI role(s) {', '.join(repr(x) for x in made)} on {info['table']}[{info['out']}]. In Power BI it filters the table in every page, not only the sheets that used it. Add the members in the Power BI service (Security), check that Tableau user names match the sign-in e-mails, and test the row counts per person with View as.",
                              f"O filtro de usuário '{uf['name']}' virou o(s) papel(is) do Power BI {', '.join(repr(x) for x in made)} em {info['table']}[{info['out']}]. No Power BI ele filtra a tabela em todas as páginas, não só nas planilhas que o usavam. Adicione os membros no serviço do Power BI (Segurança), confira se os nomes de usuário do Tableau batem com os e-mails de login e teste a contagem de linhas por pessoa com Exibir como.", uf["name"]))
    return roles


# ====================================================================== Tableau -> Power BI
def tableau_to_powerbi(model):
    fmap = model["_fieldmap"]
    tables = {t["name"]: t for t in model["tables"]}
    for t in model["tables"]:
        t["measures"], t["calc_columns"] = [], []
    notes = list(model["findings"])
    if not model["tables"]:
        raise ValueError("the workbook has no data source to convert")
    first_table = model["tables"][0]["name"]
    measure_names = set()
    col_names = {t["name"]: {c["name"].lower() for c in t["columns"]} for t in model["tables"]}
    # ---- parameters: a what-if parameter (its own table, a slicer column and a "Value" measure) when Tableau
    # gives the values people pick from (a range with both ends, or a list); a fixed measure otherwise
    table_names = {t["name"].lower() for t in model["tables"]}
    param_tables, fixed = [], 0
    for p in model["params"]:
        info = fmap[("Parameters", p["id"])]
        r = bf.tableau_to_dax(p["value"] or "0", {}, first_table)
        series = _whatif_series(p)
        if series:
            tname = _uniq(p["name"], table_names)
            info["out"] = _uniq(f"{p['name']} Value", measure_names)
            info["ptable"], info["pcol"], info["whatif"] = tname, p["name"], True
            col = {"name": p["name"], "source": "[Value]", "type": p["type"] if p["type"] in ("integer", "real", "string", "date") else "real",
                   "whatif": series.startswith("GENERATESERIES")}
            fmt = _param_format(p)
            if fmt:
                col["format"] = fmt
            param_tables.append({"name": tname, "columns": [col], "src": {"kind": "calc", "cls": "dax", "dax": series}, "whatif": True,
                                 "measures": [{"name": info["out"], "dax": f"SELECTEDVALUE({bf.q_dax_table(tname)}{bf.q_dax_col(p['name'])}, {r['dax']})",
                                               "format": fmt, "desc": f"Tableau parameter [{p['name']}]: the value picked on the slicer, {r['dax']} when nothing or several are picked."}],
                                 "calc_columns": []})
            continue
        fixed += 1
        info["out"] = _uniq(info["out"], measure_names)
        tables[first_table]["measures"].append({"name": info["out"], "dax": r["dax"], "folder": "Parameters",
                                                "desc": "Tableau parameter. People change it on the dashboard in Tableau: make it a what-if parameter or a slicer table if they still need to."})
    if param_tables:
        notes.append(biread.F("review", "calc", f"{len(param_tables)} parameter(s) became what-if parameters: a table with the values to pick from and a measure that reads the pick ({', '.join(t['name'] for t in param_tables[:6])}). Check the default value and the step.",
                              f"{len(param_tables)} parâmetro(s) viraram parâmetros hipotéticos: uma tabela com os valores para escolher e uma medida que lê a escolha ({', '.join(t['name'] for t in param_tables[:6])}). Confira o valor padrão e o passo."))
    if fixed:
        notes.append(biread.F("review", "calc", f"{fixed} parameter(s) accept any value in Tableau, so they became fixed measures in a Parameters folder. If people change them on the dashboard, turn each into a what-if parameter (Modeling > New parameter).",
                              f"{fixed} parâmetro(s) aceitam qualquer valor no Tableau, então viraram medidas fixas numa pasta Parameters. Se as pessoas alteram no dashboard, transforme cada um em parâmetro hipotético (Modelagem > Novo parâmetro)."))
    # ---- calculations: aggregate (measure) or row level (calculated column)?
    calcs = model["calcs"]
    trees = {}
    for c in calcs:
        try:
            trees[(c["ds"], c["id"])] = bf.parse_tableau(c["formula"])
        except bf.FormulaError:
            trees[(c["ds"], c["id"])] = None
    is_agg = {}
    changed = True
    while changed:
        changed = False
        for c in calcs:
            key = (c["ds"], c["id"])
            if is_agg.get(key):
                continue
            tree = trees[key]
            if tree is None:
                val = c.get("role") == "measure"
            else:
                val = bf.tableau_is_agg(tree, lambda nm: is_agg.get((c["ds"], nm), False))
            if val and not is_agg.get(key):
                is_agg[key] = True
                changed = True
    # the home table of a calculation: where most of the columns it reads live
    def home_of(c, seen=()):
        tree = trees[(c["ds"], c["id"])]
        counts = {}
        if tree is not None:
            for n in bf.walk(tree):
                if n[0] == "field":
                    info = fmap.get((c["ds"], n[1]))
                    if not info:
                        continue
                    if info["kind"] == "column":
                        counts[info["table"]] = counts.get(info["table"], 0) + 1
                    elif info["kind"] == "calc" and n[1] not in seen:
                        other = next((x for x in calcs if x["ds"] == c["ds"] and x["id"] == n[1]), None)
                        if other:
                            h = home_of(other, seen + (c["id"],))
                            counts[h] = counts.get(h, 0) + 1
        return max(counts, key=counts.get) if counts else c["table"]

    for c in calcs:
        key = (c["ds"], c["id"])
        info = fmap[key]
        info["table"] = c["table"] = home_of(c) if home_of(c) in tables else first_table
        if is_agg.get(key):
            info["kind"] = "aggcalc"
            nm = _uniq(c["name"], measure_names)
            if nm.lower() in col_names[info["table"]]:
                nm = _uniq(nm + " (measure)", measure_names)
            info["out"] = nm
        else:
            info["kind"] = "rowcalc"
            info["out"] = _uniq(c["name"], col_names[info["table"]])
    out_calcs = []
    by_ds = {}
    for (dsn, internal), info in fmap.items():
        by_ds.setdefault(dsn, {})[internal] = info
    params = by_ds.get("Parameters", {})
    pretty_names = {k[1]: v.get("pcol") or v["out"] for k, v in fmap.items()}
    level_of = {}
    visual_keys = set()
    for c in calcs:
        key = (c["ds"], c["id"])
        info = fmap[key]
        fields = dict(params)
        fields.update(by_ds.get(c["ds"], {}))
        # translators know three kinds; a calc not yet classified cannot be here
        fields = {k: v for k, v in fields.items() if v["kind"] in ("column", "rowcalc", "aggcalc", "param")}
        vr = bf.tableau_to_visual(c["formula"], fields, info["table"]) if info["kind"] == "aggcalc" else None
        if vr and vr["level"] != "manual":
            # a table calculation: base measures in the model, the calculation itself on each visual that shows it
            expr, bases = vr["expr"], []
            for i, bd in enumerate(vr["bases"]):
                m = re.fullmatch(r"\[([^\]]+)\]", bd)
                if m:
                    home = next((v["table"] for v in fields.values() if v["kind"] == "aggcalc" and v["out"] == m.group(1)), info["table"])
                    bases.append({"table": home, "name": m.group(1), "measure": True})
                else:
                    nm = _uniq(f"{info['out']} (base)" if len(vr["bases"]) == 1 else f"{info['out']} (base {i + 1})", measure_names)
                    tables[info["table"]]["measures"].append({"name": nm, "dax": bd, "format": "", "desc": f"Base of the visual calculation [{info['out']}]."})
                    bases.append({"table": info["table"], "name": nm, "measure": True})
                expr = expr.replace("{{B%d}}" % i, bf.q_dax_col(bases[-1]["name"]))
            info["visual"] = {"expr": expr, "bases": bases}
            level_of[key] = vr["level"]
            visual_keys.add(key)
            out_calcs.append({"name": info["out"], "kind": "visual", "table": info["table"], "source": _pretty(c["formula"], pretty_names),
                              "target": expr, "level": vr["level"], "why": vr["why"]})
            continue
        r = bf.tableau_to_dax(c["formula"], fields, info["table"])
        dax = r["dax"]
        for i, lod in reversed(list(enumerate(r["lods"], 1))):
            lname = _uniq(f"{info['out']} (fixed {i})" if len(r["lods"]) > 1 else f"{info['out']} (fixed)", col_names.setdefault(lod["table"], set()))
            # a nested FIXED names an earlier one
            lod_dax = lod["dax"]
            dax = dax.replace(f"[LOD {i}]", bf.q_dax_col(lname))
            for other in r["lods"]:
                other["dax"] = other["dax"].replace(f"[LOD {i}]", bf.q_dax_col(lname))
            tables[lod["table"]]["calc_columns"].append({"name": lname, "dax": lod_dax})
        fmt = ""
        for pat, f in T_FORMAT:
            if re.search(pat, c.get("tformat") or ""):
                fmt = f
                break
        source = _pretty(c["formula"], pretty_names)
        level = r["level"]
        if level == "manual":
            desc = "NEEDS A PERSON. Original Tableau formula:\n" + source
        else:
            desc = ""
        if info["kind"] == "aggcalc":
            tables[info["table"]]["measures"].append({"name": info["out"], "dax": dax, "format": fmt, "desc": desc})
        else:
            if r["measure"]:
                level = "manual"
                r["why"].append({"level": "manual", "en": "The formula mixes row values and aggregates in a way that has no single DAX form.", "pt": "A fórmula mistura valores de linha e agregações de um jeito que não tem uma forma única em DAX."})
            reads = [v["out"] for v in params.values() if v.get("whatif") and bf.q_dax_col(v["out"]) in dax]
            if reads and level != "manual":
                level = "review"
                r["why"].append({"level": "review", "en": f"Reads the what-if parameter [{reads[0]}] in a calculated column: it is computed at refresh and keeps the default value. Make it a measure if the slicer must change it.",
                                 "pt": f"Lê o parâmetro hipotético [{reads[0]}] numa coluna calculada: ela é calculada na atualização e fica com o valor padrão. Transforme em medida se a segmentação precisa mudá-la."})
            tables[info["table"]]["calc_columns"].append({"name": info["out"], "dax": dax, "format": fmt})
        level_of[key] = level
        out_calcs.append({"name": info["out"], "kind": "measure" if info["kind"] == "aggcalc" else "column", "table": info["table"],
                          "source": source, "target": dax, "level": level, "why": r["why"]})
    # a calculation that reads a manual one is not done either
    again = True
    while again:
        again = False
        for c, oc in zip(calcs, out_calcs):
            tree = trees[(c["ds"], c["id"])]
            if tree is None:
                continue
            for n in bf.walk(tree):
                if n[0] == "field" and (c["ds"], n[1]) in visual_keys and oc["level"] != "manual" and oc["kind"] != "visual":
                    oc["level"] = level_of[(c["ds"], c["id"])] = "manual"
                    oc["why"].append({"level": "manual", "en": f"It reads [{pretty_names.get(n[1], n[1])}], a table calculation that lives on the charts in Power BI: rebuild it as a visual calculation too.",
                                      "pt": f"Usa [{pretty_names.get(n[1], n[1])}], um cálculo de tabela que no Power BI fica nos gráficos: refaça também como cálculo visual."})
                    again = True
                if n[0] == "field" and level_of.get((c["ds"], n[1])) == "manual" and oc["level"] != "manual":
                    oc["level"] = level_of[(c["ds"], c["id"])] = "manual"
                    oc["why"].append({"level": "manual", "en": f"It reads [{pretty_names.get(n[1], n[1])}], which needs a person first.", "pt": f"Usa [{pretty_names.get(n[1], n[1])}], que precisa de uma pessoa antes."})
                    again = True
    calc_level = {(oc["table"], oc["name"]): oc["level"] for oc in out_calcs}
    # ---- relationships
    rels = []
    seen_pairs = set()
    for r in model["rels"]:
        pair = frozenset((r["from"][0], r["to"][0]))
        if r["from"][0] == r["to"][0]:
            continue
        rel = dict(r)
        if pair in seen_pairs:
            rel["active"] = False
            notes.append(biread.F("review", "model", f"Two relationships link {r['from'][0]} and {r['to'][0]}: Power BI keeps one active. The second was created inactive.",
                                  f"Duas relações ligam {r['from'][0]} e {r['to'][0]}: o Power BI mantém uma ativa. A segunda foi criada inativa."))
        seen_pairs.add(pair)
        rels.append(rel)
        if r.get("guess"):
            how = f"a {r['join']} join" if r.get("join") else "a relationship"
            notes.append(biread.F("review", "model", f"{r['from'][0]}[{r['from'][1]}] -> {r['to'][0]}[{r['to'][1]}] comes from {how} in Tableau, which does not say which side is unique. It was written many-to-one: the '{r['to'][0]}' side must hold each key once. Swap it if it is the other way round.",
                                  f"{r['from'][0]}[{r['from'][1]}] -> {r['to'][0]}[{r['to'][1]}] vem de {'um join ' + r['join'] if r.get('join') else 'uma relação'} no Tableau, que não diz qual lado é único. Foi escrita como muitos-para-um: o lado '{r['to'][0]}' precisa ter cada chave uma vez só. Inverta se for o contrário."))
    rls_roles = _tableau_rls(model, fmap, notes)
    for t in model["tables"]:
        if t["src"].get("kind") == "sql":
            sql = t["src"].get("sql", "")
            lvl = "manual" if "[Parameters]" in sql or re.search(r"<\s*Parameters\.", sql) else "review"
            if t["src"].get("moved_from"):
                continue
            notes.append(biread.F(lvl, "source", f"'{t['name']}' is custom SQL. It was carried as a native query, word for word" + (", but it uses a Tableau parameter: replace it with a Power Query parameter." if lvl == "manual" else ". If the database is also changing, convert it with the Shiftproof SQL converter."),
                                  f"'{t['name']}' é SQL customizado. Foi levado como consulta nativa, palavra por palavra" + (", mas usa um parâmetro do Tableau: troque por um parâmetro do Power Query." if lvl == "manual" else ". Se o banco também vai mudar, converta com o conversor de SQL do Shiftproof."), t["name"]))
    # ---- visuals
    agg_measures = {}

    def resolve(u, sheet_notes):
        info = fmap.get((u.get("ds"), u["field"]))
        if not info or info["kind"] in ("missing",):
            sheet_notes.append(biread.F("manual", "visual", f"Field [{u['field']}] could not be placed (a set, group, bin or a field of another data source).",
                                        f"O campo [{u['field']}] não pôde ser colocado (conjunto, grupo, bin ou campo de outra fonte de dados)."))
            return None
        if info["kind"] == "param":
            return {"table": info.get("ptable", first_table), "name": info["out"], "measure": True}
        if info["kind"] == "aggcalc":
            if info.get("visual"):
                return {"table": info["table"], "name": info["out"], "measure": True, "calc": True, "visual": info["visual"]}
            return {"table": info["table"], "name": info["out"], "measure": True, "calc": True}
        agg = u.get("agg")
        if agg and agg != "attr":
            key = (info["table"], info["out"], agg)
            if key not in agg_measures:
                nm = _uniq(f"{AGG_LABEL.get(agg, agg)} {info['out']}", measure_names)
                col = bf.q_dax_table(info["table"]) + bf.q_dax_col(info["out"])
                tables[info["table"]]["measures"].append({"name": nm, "dax": f"{AGG_DAX.get(agg, 'SUM')}({col})"})
                agg_measures[key] = nm
            return {"table": info["table"], "name": agg_measures[key], "measure": True, "of": info["out"]}
        if u.get("date") in DATE_DAX:
            label, expr = DATE_DAX[u["date"]]
            nm = f"{info['out']} ({label})"
            t = tables[info["table"]]
            if nm.lower() not in col_names[info["table"]]:
                col_names[info["table"]].add(nm.lower())
                cc = {"name": nm, "dax": expr.format(c=bf.q_dax_table(info["table"]) + bf.q_dax_col(info["out"]))}
                if u["date"].startswith("t"):
                    cc["format"] = "Short Date"
                t["calc_columns"].append(cc)
            return {"table": info["table"], "name": nm}
        return {"table": info["table"], "name": info["out"], "calc": info["kind"] == "rowcalc"}

    PB = {"column": "clusteredColumnChart", "bar": "clusteredBarChart", "line": "lineChart", "area": "areaChart", "pie": "pieChart", "scatter": "scatterChart",
          "table": "tableEx", "matrix": "pivotTable", "card": "card", "map": "map", "filledmap": "filledMap", "treemap": "treemap"}
    visuals = {}
    out_visuals = []
    for s in model["sheets"]:
        sn = list(s["notes"])
        R = {role: [x for x in (resolve(u, sn) for u in us) if x] for role, us in s["shelves"].items()}
        g = lambda k: R.get(k, [])
        kind = s["kind"]
        vtype = PB.get(kind)
        roles = {}
        if kind in ("column", "bar", "line", "area"):
            roles = {"Category": g("category"), "Y": g("values"), "Series": g("series")[:1]}
            if g("series") and kind in ("column", "bar"):
                vtype = "columnChart" if kind == "column" else "barChart"       # Tableau stacks coloured bars
            if len(g("values")) > 1 and g("series"):
                roles["Series"] = []
                sn.append(biread.F("review", "visual", "Several measures and a colour dimension: Power BI charts take one or the other. The colour dimension was left out.",
                                   "Várias medidas e uma dimensão na cor: os gráficos do Power BI aceitam uma coisa ou outra. A dimensão da cor ficou de fora."))
        elif kind == "pie":
            roles = {"Category": g("category")[:1], "Y": g("values")[:1]}
        elif kind == "scatter":
            roles = {"X": g("x")[:1], "Y": g("y")[:1], "Category": g("detail")[:1], "Series": g("series")[:1], "Size": g("size")[:1]}
        elif kind == "table":
            roles = {"Values": g("category") + g("values")}
        elif kind == "matrix":
            roles = {"Rows": g("rows"), "Columns": g("cols"), "Values": g("values")}
        elif kind == "card":
            roles = {"Values": g("values")}
            if len(g("values")) > 1:
                vtype = "multiRowCard"
        elif kind in ("map", "filledmap"):
            roles = {"Category": g("category")[:1], "Size": g("size")[:1], "Series": g("series")[:1]}
            if kind == "filledmap":
                roles = {"Category": g("category")[:1], "Series": g("series")[:1]}
            sn.append(biread.F("review", "visual", "Maps place points by name: set the data category (country, state, city) on the location column and check a few points.",
                               "Mapas posicionam os pontos pelo nome: defina a categoria de dados (país, estado, cidade) na coluna de local e confira alguns pontos."))
        elif kind == "treemap":
            roles = {"Group": g("category")[:1], "Values": g("values")[:1]}
        used = [x for us in roles.values() for x in us]
        if vtype and not used:
            sn.append(biread.F("manual", "visual", "No field of this sheet could be placed: rebuild the visual by hand.", "Nenhum campo desta planilha pôde ser colocado: refaça o visual à mão."))
            vtype = None
        if kind == "unknown" and not sn:
            sn.append(biread.F("manual", "visual", "This chart type has no built-in Power BI visual.", "Este tipo de gráfico não tem visual nativo no Power BI."))
        filters = []
        for f in s["filters"]:
            if f.get("values") is None:
                continue
            fu = dict(f["use"])
            fu["agg"] = None
            x = resolve(fu, sn)
            if x and not x.get("measure"):
                filters.append({"field": x, "values": f["values"], "exclude": f.get("exclude", False)})
        if s.get("actions"):
            sn.append(biread.F("review", "interaction", "This sheet is the target of a dashboard action. Power BI filters visuals on click by default: check it behaves the same.",
                               "Esta planilha é alvo de uma ação de dashboard. O Power BI já filtra os visuais ao clicar: confira se o comportamento é o mesmo."))
        if s.get("sorted"):
            sn.append(biread.F("review", "visual", "The sort order is not carried: set it again on the visual.", "A ordenação não é levada: defina de novo no visual."))
        for x in used:
            lv = calc_level.get((x["table"], x["name"]))
            if lv in ("review", "manual"):
                sn.append(biread.F(lv, "calc", f"Uses [{x['name']}], which is marked {lv}.", f"Usa [{x['name']}], que está marcado como {'revisar' if lv == 'review' else 'manual'}."))
        level = worst([n["level"] for n in sn])
        if vtype is None:
            level = "manual"
        visuals[s["name"]] = {"type": vtype, "roles": roles, "title": s.get("title") or s["name"], "filters": filters, "level": level, "sheet": s["name"]}
        out_visuals.append({"name": s["name"], "page": "", "from": f"{s['raw']} ({kind})" if s["raw"] != "Automatic" else kind, "to": vtype or "-", "level": level, "why": sn})
    # ---- pages
    pages = []
    placed = set()
    for d in model["pages"]:
        W, H = 1280, 720
        if d["w"] and d["h"]:
            H = int(round(W * d["h"] / d["w"]))
        page = {"name": d["name"], "w": W, "h": H, "visuals": []}
        for it in d["items"]:
            x, y, w, h = it["box"]
            box = [x * W, y * H, max(w * W, 40), max(h * H, 30)]
            if it["kind"] == "sheet" and it["ref"] in visuals:
                v = visuals[it["ref"]]
                placed.add(it["ref"])
                for ov in out_visuals:
                    if ov["name"] == it["ref"] and not ov["page"]:
                        ov["page"] = d["name"]
                if v["type"]:
                    page["visuals"].append({**v, "box": box})
                else:
                    page["visuals"].append({"type": "textbox", "text": f"Rebuild by hand: {it['ref']}", "box": box})
            elif it["kind"] == "title" and (d.get("title") or d["name"]):
                page["visuals"].append({"type": "textbox", "text": d.get("title") or d["name"], "size": "20pt", "box": box})
            elif it["kind"] == "text" and it["ref"]:
                page["visuals"].append({"type": "textbox", "text": it["ref"], "box": box})
            elif it["kind"] == "filter":
                m = biread._REF.fullmatch((it.get("param") or "").strip())
                if m:
                    us = biread._uses(it["param"], {}, set())
                    x_ = resolve({**us[0], "agg": None}, []) if us else None
                    if x_ and not x_.get("measure"):
                        page["visuals"].append({"type": "slicer", "roles": {"Values": [x_]}, "title": "", "filters": [], "box": box})
            elif it["kind"] == "param" and _param_slicer(it, fmap):
                page["visuals"].append({"type": "slicer", "roles": {"Values": [_param_slicer(it, fmap)]}, "title": "", "filters": [], "box": box})
            elif it["kind"] == "param":
                notes.append(biread.F("review", "interaction", f"Dashboard '{d['name']}' shows a parameter control. It was not placed: add a slicer for the what-if parameter.",
                                      f"O dashboard '{d['name']}' mostra um controle de parâmetro. Não foi colocado: adicione uma segmentação para o parâmetro hipotético."))
            elif it["kind"] in ("image", "web"):
                notes.append(biread.F("review", "visual", f"Dashboard '{d['name']}' has an image or web page object: add it again in Power BI.",
                                      f"O dashboard '{d['name']}' tem uma imagem ou página web: adicione de novo no Power BI."))
        if d.get("devices"):
            notes.append(biread.F("review", "visual", f"Dashboard '{d['name']}' has phone or tablet layouts: build the mobile layout in Power BI.",
                                  f"O dashboard '{d['name']}' tem layouts de celular ou tablet: monte o layout móvel no Power BI."))
        pages.append(page)
    for s in model["sheets"]:
        if s["name"] in placed:
            continue
        v = visuals[s["name"]]
        for ov in out_visuals:
            if ov["name"] == s["name"]:
                ov["page"] = s["name"]
        page = {"name": s["name"], "w": 1280, "h": 720, "visuals": []}
        if v["type"]:
            page["visuals"].append({**v, "box": [20, 20, 1240, 680]})
        else:
            page["visuals"].append({"type": "textbox", "text": f"Rebuild by hand: {s['name']}", "box": [20, 20, 1240, 100]})
        pages.append(page)
    plan = {"name": model["name"], "tables": model["tables"] + param_tables, "rels": rels, "pages": pages, "roles": rls_roles}
    return plan, out_calcs, out_visuals, notes


# ====================================================================== Power BI -> Tableau
_GS = re.compile(r"\s*GENERATESERIES\s*\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*(?:,\s*(-?[\d.]+)\s*)?\)\s*$", re.I)


def _whatif_params(model):
    """Power BI what-if parameters (a GENERATESERIES table read by SELECTEDVALUE) -> Tableau parameters.
    Returns ({table name}, {measure name: parameter}); the tables leave the model, the measures become the parameter."""
    found, by_measure = set(), {}
    for t in model["tables"]:
        m = _GS.match(t["src"].get("dax") or "") if t["src"].get("kind") == "calc" else None
        if not m or len(t["columns"]) != 1:
            continue
        col = t["columns"][0]["name"]
        tq = r"(?:'%s'|%s)" % (re.escape(t["name"].replace("'", "''")), re.escape(t["name"]))
        pat = re.compile(r"\s*SELECTEDVALUE\s*\(\s*%s\s*\[%s\]\s*(?:,\s*(-?[\d.]+)\s*)?\)\s*$" % (tq, re.escape(col)), re.I)
        reads = [c for c in model["calcs"] if not c.get("column") and pat.match(c["formula"])]
        others = [c for c in model["calcs"] if re.search(r"%s\s*\[%s\]" % (tq, re.escape(col)), c["formula"]) and c not in reads]
        if not reads or others:
            continue
        lo, hi, step = m.group(1), m.group(2), m.group(3) or "1"
        num = lambda x: float(x) if "." in x else int(x)
        typ = "integer" if all(re.fullmatch(r"-?\d+", x) for x in (lo, hi, step)) else "real"
        for c in reads:
            dv = pat.match(c["formula"]).group(1) or lo
            k = len(by_measure) + 1
            by_measure[c["name"]] = {"id": f"Parameter {k}", "caption": col if len(reads) == 1 else c["name"], "type": typ, "value": str(num(dv)),
                                     "range": {"min": num(lo), "max": num(hi), "step": num(step)}, "table": t["name"]}
        found.add(t["name"])
    return found, by_measure


def _powerbi_rls(model, columns, measures, calcs, out_calcs, notes, used):
    """Power BI roles -> one boolean "Row filter (table)" per filtered table. Power BI shows a person the rows of the roles
    they belong to; in Tableau the same is ISMEMBEROF(group named like the role) AND the role's filter, ORed over the roles."""
    roles = model.get("roles") or []
    if not roles:
        return
    tables = []
    for r in roles:
        for t, _e in r["perms"]:
            if t not in tables:
                tables.append(t)
    for t in tables:
        parts, why, bad = [], [], []
        for r in roles:
            grp = 'ISMEMBEROF("' + r["name"].replace('"', '""') + '")'
            expr = next((e for tt, e in r["perms"] if tt == t), None)
            if expr is None:
                parts.append(grp)
                continue
            tr = bf.dax_to_tableau(expr, columns, measures, t, True)
            if tr["level"] == "manual":
                bad.append(f"{r['name']}: {' '.join(expr.split())[:80]}")
                continue
            why += tr["why"]
            parts.append(f"({grp} AND ({tr['formula']}))")
        if bad:
            notes.append(biread.F("manual", "security", f"Row-level security on {t} could not be translated ({'; '.join(bad[:3])}). Rebuild it as a user filter or a data policy and test the row counts per role.",
                                  f"A segurança por linha em {t} não pôde ser traduzida ({'; '.join(bad[:3])}). Refaça como filtro de usuário ou política de dados e teste a contagem de linhas por papel.", t))
            continue
        cid = "Calculation_" + str(int(biwrite._id20(model["name"], t, "rls")[:15], 16))[:19]
        caption = _uniq(f"Row filter ({t})", used)
        formula = "\nOR ".join(parts)
        calcs.append({"id": cid, "caption": caption, "formula": formula, "type": "boolean", "role": "dimension"})
        out_calcs.append({"name": caption, "kind": "column", "table": t, "source": "; ".join(f"{r['name']}: {e.strip()}" for r in roles for tt, e in r["perms"] if tt == t),
                          "target": formula, "level": "review", "why": why + [{"level": "review", "en": "Row-level security: see the security finding.", "pt": "Segurança por linha: veja o achado de segurança."}], "_id": cid})
        notes.append(biread.F("review", "security", f"The Power BI role(s) {', '.join(repr(r['name']) for r in roles)} became the calculated field [{caption}]. Add it as a data source filter kept at True (or use it in a data policy), create groups with the same names as the roles on Tableau Server or Cloud, and test the row counts per person. USERPRINCIPALNAME() became USERNAME(): check that Tableau user names match the sign-in e-mails.",
                              f"O(s) papel(is) do Power BI {', '.join(repr(r['name']) for r in roles)} viraram o campo calculado [{caption}]. Adicione como filtro da fonte de dados mantido em Verdadeiro (ou use numa política de dados), crie grupos com os mesmos nomes dos papéis no Tableau Server ou Cloud e teste a contagem de linhas por pessoa. USERPRINCIPALNAME() virou USERNAME(): confira se os nomes de usuário do Tableau batem com os e-mails de login.", t))


def powerbi_to_tableau(model):
    notes = list(model["findings"])
    if not model["tables"]:
        raise ValueError("the project has no table to convert")
    whatif_tables, whatif = _whatif_params(model)
    if whatif:
        model = dict(model, tables=[t for t in model["tables"] if t["name"] not in whatif_tables])
        notes = [n for n in notes if not any(n["en"].startswith(f"'{t}' is a calculated table") for t in whatif_tables)]
        notes.append(biread.F("review", "calc", f"{len(whatif)} what-if parameter(s) became Tableau parameters with the same range and step ({', '.join(p['caption'] for p in whatif.values())}). Show the parameter control on the dashboards where the slicer was.",
                              f"{len(whatif)} parâmetro(s) hipotético(s) viraram parâmetros do Tableau com a mesma faixa e passo ({', '.join(p['caption'] for p in whatif.values())}). Mostre o controle do parâmetro nos dashboards onde estava a segmentação."))
    used = set()
    tables = []
    columns = {}        # (table, column) -> {"name": Tableau field name, "type"}
    tid = {}
    for t in model["tables"]:
        tid[t["name"]] = re.sub(r"\W+", "_", t["name"]) + "_" + biwrite._id20(model["name"], t["name"]).upper() + "ABCDEF012345"[:12]
        cols = []
        for c in t["columns"]:
            local = _uniq(c["name"], used, t["name"])
            columns[(t["name"], c["name"])] = {"name": local, "type": c["type"]}
            cols.append({"name": c["source"] if t["src"].get("kind") in ("table", "sql") else c["name"], "local": local, "type": c["type"], "geo": c.get("geo"), "hidden": c.get("hidden"),
                         "caption": None})
        tables.append({"name": t["name"], "id": tid[t["name"]], "columns": cols, "src": t["src"]})
    # calculations get internal ids; their captions are the names people see
    measures = {}
    calc_defs = []
    for i, c in enumerate(model["calcs"]):
        cid = "Calculation_" + str(int(biwrite._id20(model["name"], c["table"], c["name"])[:15], 16))[:19]
        caption = _uniq(c["name"], used, c["table"])
        if c.get("column"):
            columns[(c["table"], c["name"])] = {"name": cid, "type": c.get("type", "real")}
        else:
            measures[c["name"]] = cid
        calc_defs.append((c, cid, caption))
    pretty = {cid: caption for _c, cid, caption in calc_defs}
    out_calcs, calcs, helpers = [], [], set()
    level_of = {}
    for c, cid, caption in calc_defs:
        if not c.get("column") and c["name"] in whatif:
            r = {"formula": f"[Parameters].{biwrite.tb(whatif[c['name']]['id'])}", "level": "auto", "why": [], "helpers": []}
        else:
            r = bf.dax_to_tableau(c["formula"], columns, measures, c["table"], bool(c.get("column")))
        formula = r["formula"]
        level = r["level"]
        if level == "manual":
            dax_one_line = " ".join(c["formula"].split())
            formula = f"// NEEDS A PERSON. Original DAX: {dax_one_line}\n{formula}"
        helpers.update(r["helpers"])
        typ = c.get("type", "real") if c.get("column") else "real"
        role = "measure" if not c.get("column") else ("measure" if typ in ("integer", "real") and False else "dimension")
        calcs.append({"id": cid, "caption": caption, "formula": formula, "type": typ, "role": role, "hidden": c.get("hidden")})
        level_of[cid] = level
        out_calcs.append({"name": caption, "kind": "column" if c.get("column") else "measure", "table": c["table"], "source": c["formula"].strip(),
                          "target": _pretty(r["formula"], pretty), "level": level, "why": r["why"], "_id": cid})
    for tname in sorted(helpers):
        t = next((x for x in tables if x["name"] == tname), None)
        hid = f"Rows ({tname})"
        if t and t["columns"]:
            first = t["columns"][0]["local"]
            calcs.append({"id": hid, "caption": None, "formula": f"IF ISNULL({biwrite.tb(first)}) THEN 1 ELSE 1 END", "type": "integer", "role": "measure"})
        else:
            calcs.append({"id": hid, "caption": None, "formula": "1", "type": "integer", "role": "measure"})
    again = True
    while again:
        again = False
        for oc, cd in zip(out_calcs, calcs):
            if oc["level"] == "manual":
                continue
            for m in re.finditer(r"\[(Calculation_\d+)\]", cd["formula"]):
                if level_of.get(m.group(1)) == "manual":
                    oc["level"] = level_of[oc["_id"]] = "manual"
                    oc["why"].append({"level": "manual", "en": f"It reads [{pretty.get(m.group(1))}], which needs a person first.", "pt": f"Usa [{pretty.get(m.group(1))}], que precisa de uma pessoa antes."})
                    again = True
                    break
    _powerbi_rls(model, columns, measures, calcs, out_calcs, notes, used)
    # relationships (Tableau has no inactive ones; the reader already said so)
    rels = []
    for r in model["rels"]:
        if not r.get("active", True):
            continue
        a, b = columns.get(tuple(r["from"])), columns.get(tuple(r["to"]))
        if a and b and r["from"][0] in tid and r["to"][0] in tid:
            rels.append({"from": (r["from"][0], a["name"]), "to": (r["to"][0], b["name"])})
    linked = {x for r in rels for x in (r["from"][0], r["to"][0])}
    if len(tables) > 1:
        loose = [t["name"] for t in tables if t["name"] not in linked]
        # Tableau wants every table of a data source related to another one
        if loose and linked:
            notes.append(biread.F("review", "model", f"Table(s) with no relationship ({', '.join(loose[:6])}): Tableau needs every table in a data source linked to another. They were left out of the data source: add them as a second data source if a sheet needs them.",
                                  f"Tabela(s) sem relação ({', '.join(loose[:6])}): o Tableau precisa de toda tabela da fonte ligada a outra. Ficaram fora da fonte de dados: adicione como uma segunda fonte se alguma planilha precisar."))
            tables = [t for t in tables if t["name"] in linked]
        elif loose and not linked:
            notes.append(biread.F("review", "model", "The model has several tables and no relationship. Only the first table was written to the data source.",
                                  "O modelo tem várias tabelas e nenhuma relação. Só a primeira tabela foi escrita na fonte de dados."))
            tables = tables[:1]
    kept = {t["name"] for t in tables}
    for t in model["tables"]:
        if t["name"] in kept and t["src"].get("kind") == "sql" and not t["src"].get("moved_from"):
            notes.append(biread.F("review", "source", f"'{t['name']}' reads a native SQL query. It was carried as custom SQL, word for word. If the database is also changing, convert it with the Shiftproof SQL converter.",
                                  f"'{t['name']}' lê uma consulta SQL nativa. Foi levada como SQL customizado, palavra por palavra. Se o banco também vai mudar, converta com o conversor de SQL do Shiftproof.", t["name"]))
    calc_level = {oc["name"]: oc["level"] for oc in out_calcs}
    col_type = {v["name"]: v["type"] for v in columns.values()}

    def resolve(u, sn):
        if u.get("measure"):
            cid = measures.get(u["field"])
            if not cid:
                sn.append(biread.F("manual", "visual", f"Measure [{u['field']}] was not found in the model.", f"A medida [{u['field']}] não foi encontrada no modelo."))
                return None
            return {"local": cid, "measure": True, "label": u["field"]}
        c = columns.get((u.get("table"), u["field"]))
        if not c or u.get("table") not in kept:
            sn.append(biread.F("manual", "visual", f"Field {u.get('table')}[{u['field']}] could not be placed (a hierarchy level, a field parameter or a table left out).",
                               f"O campo {u.get('table')}[{u['field']}] não pôde ser colocado (nível de hierarquia, parâmetro de campo ou tabela que ficou de fora)."))
            return None
        out = {"local": c["name"], "label": u["field"]}
        if u.get("agg"):
            out["agg"] = u["agg"]
        elif u.get("date"):
            out["date"] = u["date"]
        return out

    MARK = {"column": "Bar", "stackedcolumn": "Bar", "bar": "Bar", "stackedbar": "Bar", "line": "Line", "area": "Area", "pie": "Pie", "scatter": "Circle",
            "table": "Text", "matrix": "Text", "card": "Text", "map": "Automatic", "filledmap": "Automatic", "treemap": "Square", "slicer": "Text",
            "funnel": "Bar", "waterfall": "Bar", "combo": "Bar"}
    sheets, out_visuals = [], []
    sheet_ok = set()
    for s in model["sheets"]:
        sn = list(s["notes"])
        R = {role: [x for x in (resolve(u, sn) for u in us) if x] for role, us in s["shelves"].items()}
        g = lambda k: R.get(k, [])
        kind = s["kind"]
        mark = MARK.get(kind)
        sh = {"name": s["name"], "mark": mark or "Automatic", "rows": [], "cols": [], "enc": {}, "filters": [], "title": s.get("title", "")}
        is_m = lambda x: bool(x.get("measure") or x.get("agg"))

        def cont(us):
            # a plain date column on an axis becomes a continuous day, so every date keeps its own point
            out = []
            for x in us:
                if not is_m(x) and not x.get("date") and col_type.get(x["local"]) in ("date", "datetime") and kind in ("line", "area"):
                    x = {**x, "date": "tday"}
                out.append(x)
            return out

        vals = g("values")
        if kind in ("column", "stackedcolumn", "line", "area", "funnel", "waterfall", "combo"):
            cat = cont(g("category"))
            if len(cat) > 1 and kind in ("line", "area"):
                sn.append(biread.F("review", "visual", "The axis has a drill hierarchy: only its first level was placed. Add the other levels to the shelf to drill.",
                                   "O eixo tem uma hierarquia de drill: só o primeiro nível foi colocado. Adicione os outros níveis à prateleira para detalhar."))
                cat = cat[:1]
            elif len(cat) > 1:
                sn.append(biread.F("review", "visual", "The axis has a drill hierarchy: all its levels were placed side by side. Remove the ones you do not want expanded.",
                                   "O eixo tem uma hierarquia de drill: todos os níveis foram colocados lado a lado. Remova os que não quer expandidos."))
            sh["cols"], sh["rows"] = cat, vals
            if g("series"):
                sh["enc"]["color"] = g("series")[:1]
        elif kind in ("bar", "stackedbar"):
            cat = g("category")
            if len(cat) > 1:
                sn.append(biread.F("review", "visual", "The axis has a drill hierarchy: all its levels were placed side by side. Remove the ones you do not want expanded.",
                                   "O eixo tem uma hierarquia de drill: todos os níveis foram colocados lado a lado. Remova os que não quer expandidos."))
            sh["rows"], sh["cols"] = cat, vals
            if g("series"):
                sh["enc"]["color"] = g("series")[:1]
        elif kind == "pie":
            sh["enc"] = {"color": g("category")[:1], "wedge-size": vals[:1]}
        elif kind == "scatter":
            sh["cols"], sh["rows"] = g("x")[:1], g("y")[:1]
            if g("category") and not g("x"):
                sh["cols"] = g("category")[:1]
            sh["enc"] = {"lod": g("detail")[:2], "color": g("series")[:1], "size": g("size")[:1]}
        elif kind in ("table", "matrix", "card", "slicer"):
            sh["rows"] = g("rows") if kind == "matrix" else g("category")
            if kind == "matrix":
                sh["cols"] = g("cols")
            if len(vals) == 1:
                sh["enc"] = {"text": vals}
            elif len(vals) > 1:
                sh["measure_values"] = vals
                sh["names_on"] = "rows" if kind == "card" and not sh["rows"] else "cols"
            if kind == "slicer":
                sn.append(biread.F("review", "interaction", "Slicer rebuilt as a list sheet. On the dashboard, choose 'Use as filter' on it (or show the filter card of that field instead).",
                                   "Segmentação refeita como uma planilha de lista. No dashboard, escolha 'Usar como filtro' nela (ou mostre o cartão de filtro desse campo)."))
        elif kind in ("map", "filledmap"):
            sh["geo"] = True
            sh["enc"] = {"lod": g("category")[:1], "size": g("size")[:1], "color": g("series")[:1]}
            sn.append(biread.F("review", "visual", "Maps need a geographic role on the location field (country, state, city). It was set from the Power BI data category when there was one: check a few points.",
                               "Mapas precisam de um papel geográfico no campo de local (país, estado, cidade). Foi definido pela categoria de dados do Power BI quando havia: confira alguns pontos."))
        elif kind == "treemap":
            sh["enc"] = {"size": vals[:1], "color": vals[:1], "text": g("category")[:1]}
        sh["enc"] = {k: v for k, v in sh["enc"].items() if v}
        placed = sh["rows"] + sh["cols"] + [x for v in sh["enc"].values() for x in v] + sh.get("measure_values", [])
        ok = bool(mark) and bool(placed)
        if mark and not placed:
            sn.append(biread.F("manual", "visual", "No field of this visual could be placed: rebuild it by hand.", "Nenhum campo deste visual pôde ser colocado: refaça à mão."))
        for f in s["filters"]:
            if f.get("complex"):
                sn.append(biread.F("review", "visual", f"The filter on [{f['use']['field']}] has a condition (advanced, top N or relative date): it was not carried. Set it again.",
                                   f"O filtro em [{f['use']['field']}] tem uma condição (avançado, top N ou data relativa): não foi levado. Configure de novo."))
                continue
            if f.get("values") is None:
                continue
            fu = {**f["use"], "agg": None}
            x = resolve(fu, sn)
            if x and not x.get("measure"):
                sh["filters"].append({"field": x, "values": f["values"], "exclude": f.get("exclude", False)})
        for x in placed:
            lv = calc_level.get(x.get("label")) if x.get("measure") else None
            if lv in ("review", "manual"):
                sn.append(biread.F(lv, "calc", f"Uses [{x['label']}], which is marked {lv}.", f"Usa [{x['label']}], que está marcado como {'revisar' if lv == 'review' else 'manual'}."))
        level = worst([n["level"] for n in sn])
        if not ok:
            level = "manual"
        else:
            sheets.append(sh)
            sheet_ok.add(s["name"])
        out_visuals.append({"name": s.get("title") or s["name"], "page": s.get("page", ""), "from": s["raw"], "to": (mark + " mark") if ok else "-", "level": level, "why": sn})
    dashboards = []
    for p in model["pages"]:
        items = []
        for it in p["items"]:
            if it["kind"] == "sheet":
                items.append({"kind": "sheet" if it["ref"] in sheet_ok else "empty", "ref": it["ref"], "box": it["box"]})
            elif it["kind"] == "text" and it["ref"].strip():
                items.append({"kind": "text", "ref": it["ref"], "box": it["box"]})
        if items:
            dashboards.append({"name": p["name"], "w": p["w"], "h": p["h"], "items": items})
    for oc in out_calcs:
        oc.pop("_id", None)
    plan = {"name": model["name"], "ds": model["name"], "tables": tables, "rels": rels, "calcs": calcs, "sheets": sheets, "dashboards": dashboards,
            "params": list(whatif.values())}
    return plan, out_calcs, out_visuals, notes


# ====================================================================== the assessment
HOURS = {"calc": {"review": 0.25, "manual": 1.0}, "visual": {"review": 0.3, "manual": 1.5}, "note": {"review": 0.25, "manual": 1.0}}
TXT = {
    "en": {"title": "BI migration assessment", "exec": "Summary", "what": "What was converted", "model": "Data model", "calcs": "Calculations", "visuals": "Visuals and pages",
           "person": "What needs a person", "detail": "Detail", "next": "Next steps", "auto": "Converted", "review": "Check", "manual": "Rebuild",
           "tables": "tables", "columns": "columns", "rels": "relationships", "name": "Name", "kind": "Kind", "status": "Status", "from": "In {src}", "to": "In {dst}",
           "why": "Why", "page": "Page", "none": "Nothing. Everything was converted automatically.",
           "verdict_hi": "Most of this report moves on its own. Plan a short review, then compare the numbers.",
           "verdict_mid": "The data model and the simple charts move on their own. A person needs to finish the rest: it is listed below with the reason.",
           "verdict_lo": "This report leans on features the other tool does not have. Expect real rebuild work: the list below says where.",
           "lead": "{name}, from {src} to {dst}, is {pct}% ready. Of {total} items, {auto} were converted automatically, {review} need a check and {manual} need to be rebuilt by a person. Estimated effort to finish: about {hours} hours.",
           "n1": "Open the converted file and connect it to the data (the connection is written; the password is not).",
           "n2": "Go through the items marked Check, then the ones marked Rebuild. The original formula is next to each one.",
           "n3": "Compare: export the same visual from both tools and compare the two files with Shiftproof. Same numbers mean the same answer.",
           "n4": "Only then switch people over.",
           "open_pbi": "Extract the whole .zip first, keep the .pbip file next to its .Report and .SemanticModel folders, then open the .pbip file in Power BI Desktop (File > Open). Enable 'Power BI Project (.pbip) save option' under preview features if your version asks for it.",
           "open_tab": "Open the .twb file in Tableau Desktop 2024.2 or later and sign in to the data source when asked.",
           "areas": {"source": "Data sources", "model": "Data model", "calc": "Calculations", "visual": "Visuals", "interaction": "Interactivity", "security": "Security"},
           "foot": "Made by Shiftproof BI {v}. The files were read on this device and never uploaded."},
    "pt": {"title": "Avaliação de migração de BI", "exec": "Resumo", "what": "O que foi convertido", "model": "Modelo de dados", "calcs": "Cálculos", "visuals": "Visuais e páginas",
           "person": "O que precisa de uma pessoa", "detail": "Detalhe", "next": "Próximos passos", "auto": "Convertido", "review": "Conferir", "manual": "Refazer",
           "tables": "tabelas", "columns": "colunas", "rels": "relações", "name": "Nome", "kind": "Tipo", "status": "Situação", "from": "No {src}", "to": "No {dst}",
           "why": "Motivo", "page": "Página", "none": "Nada. Tudo foi convertido automaticamente.",
           "verdict_hi": "A maior parte deste relatório migra sozinha. Planeje uma revisão curta e depois compare os números.",
           "verdict_mid": "O modelo de dados e os gráficos simples migram sozinhos. O restante precisa de uma pessoa: está listado abaixo com o motivo.",
           "verdict_lo": "Este relatório depende de recursos que a outra ferramenta não tem. Espere trabalho real de reconstrução: a lista abaixo mostra onde.",
           "lead": "{name}, de {src} para {dst}, está {pct}% pronto. De {total} itens, {auto} foram convertidos automaticamente, {review} precisam de conferência e {manual} precisam ser refeitos por uma pessoa. Esforço estimado para terminar: cerca de {hours} horas.",
           "n1": "Abra o arquivo convertido e conecte aos dados (a conexão vai escrita; a senha não).",
           "n2": "Passe pelos itens marcados como Conferir e depois pelos marcados como Refazer. A fórmula original está ao lado de cada um.",
           "n3": "Compare: exporte o mesmo visual das duas ferramentas e compare os dois arquivos no Shiftproof. Números iguais significam a mesma resposta.",
           "n4": "Só então mude as pessoas de ferramenta.",
           "open_pbi": "Primeiro extraia o .zip inteiro e mantenha o arquivo .pbip ao lado das pastas .Report e .SemanticModel; depois abra o .pbip no Power BI Desktop (Arquivo > Abrir). Ative a opção de salvar como Projeto do Power BI (.pbip) nos recursos de visualização se a sua versão pedir.",
           "open_tab": "Abra o arquivo .twb no Tableau Desktop 2024.2 ou mais novo e entre na fonte de dados quando pedir.",
           "areas": {"source": "Fontes de dados", "model": "Modelo de dados", "calc": "Cálculos", "visual": "Visuais", "interaction": "Interatividade", "security": "Segurança"},
           "foot": "Feito pelo Shiftproof BI {v}. Os arquivos foram lidos neste aparelho e nunca enviados."},
}
TOOL = {"tableau": "Tableau", "powerbi": "Power BI"}


def summarize(model, calcs, visuals, notes):
    c = {l: sum(1 for x in calcs if x["level"] == l) for l in LV}
    v = {l: sum(1 for x in visuals if x["level"] == l) for l in LV}
    n = {l: sum(1 for x in notes if x["level"] == l) for l in LV}
    ncols = sum(len(t["columns"]) for t in model["tables"])
    model_items = len(model["tables"]) + len(model["rels"])
    auto = c["auto"] + v["auto"] + model_items
    review = c["review"] + v["review"] + n["review"]
    manual = c["manual"] + v["manual"] + n["manual"]
    total = auto + review + manual
    hours = sum(HOURS["calc"].get(x["level"], 0) for x in calcs) + sum(HOURS["visual"].get(x["level"], 0) for x in visuals) + sum(HOURS["note"].get(x["level"], 0) for x in notes)
    hours += 0.5 if total else 0       # connecting to the data and a first look
    return {"tables": len(model["tables"]), "columns": ncols, "relationships": len(model["rels"]), "calcs": len(calcs), "visuals": len(visuals),
            "pages": len(model["pages"]), "calc": c, "visual": v, "notes": n, "auto": auto, "review": review, "manual": manual, "total": total,
            "readiness": int(round(100 * (auto + 0.5 * review) / total)) if total else 100, "hours": round(hours * 2) / 2}


def executive(result, lang="en"):
    """The first page for whoever decides: one sentence, the risk, the effort and the steps. Plain data; the page lays it out."""
    T = TXT["pt" if lang == "pt" else "en"]
    s = result["summary"]
    src, dst = TOOL[result["source"]], TOOL[result["target"]]
    share = s["manual"] / s["total"] if s["total"] else 0
    risk = "low" if s["readiness"] >= 80 and share < 0.1 else "medium" if s["readiness"] >= 50 else "high"
    num = (lambda x: f"{x:g}".replace(".", ",")) if lang == "pt" else (lambda x: f"{x:g}")
    label = {"en": {"low": "low", "medium": "medium", "high": "high"}, "pt": {"low": "baixo", "medium": "médio", "high": "alto"}}["pt" if lang == "pt" else "en"][risk]
    return {"headline": T["lead"].format(name=result["name"], src=src, dst=dst, auto=s["auto"], total=s["total"], pct=s["readiness"], review=s["review"], manual=s["manual"], hours=num(s["hours"])),
            "why": T["verdict_hi"] if risk == "low" else T["verdict_mid"] if risk == "medium" else T["verdict_lo"],
            "risk": risk, "risk_label": label, "days": num(max(0.5, round(s["hours"] / 6 * 2) / 2)) if s["hours"] else "0",
            "steps": [T["open_pbi"] if result["target"] == "powerbi" else T["open_tab"], T["n1"], T["n2"], T["n3"], T["n4"]],
            "areas": T["areas"]}


def report_markdown(result, lang="en"):
    T = TXT["pt" if lang == "pt" else "en"]
    s = result["summary"]
    src, dst = TOOL[result["source"]], TOOL[result["target"]]
    L = [f"# {T['title']}", "", f"**{result['name']}** · {src} → {dst}", "", f"## {T['exec']}", ""]
    ex = executive(result, lang)
    L += [f"**{ex['headline']}**", "", ex["why"], ""]
    L += [f"| | {T['auto']} | {T['review']} | {T['manual']} |", "| --- | ---: | ---: | ---: |",
          f"| {T['model']} ({s['tables']} {T['tables']}, {s['columns']} {T['columns']}, {s['relationships']} {T['rels']}) | {s['tables'] + s['relationships']} | {sum(1 for n in result['findings'] if n['level'] == 'review' and n['area'] in ('model', 'source'))} | {sum(1 for n in result['findings'] if n['level'] == 'manual' and n['area'] in ('model', 'source'))} |",
          f"| {T['calcs']} | {s['calc']['auto']} | {s['calc']['review']} | {s['calc']['manual']} |",
          f"| {T['visuals']} | {s['visual']['auto']} | {s['visual']['review']} | {s['visual']['manual']} |", ""]
    L += [f"## {T['person']}", ""]
    todo = [n for n in result["findings"] if n["level"] != "auto"]
    if not todo and not s["calc"]["review"] and not s["calc"]["manual"] and not s["visual"]["review"] and not s["visual"]["manual"]:
        L += [T["none"], ""]
    for area in ("source", "model", "security", "interaction", "visual", "calc"):
        items = [n for n in todo if n["area"] == area]
        if items:
            L += [f"### {T['areas'][area]}", ""]
            for n in sorted(items, key=lambda n: -LV[n["level"]]):
                L.append(f"- **{T[n['level']]}**: {n[lang if lang in ('en', 'pt') else 'en']}")
            L.append("")
    L += [f"## {T['detail']}", "", f"### {T['calcs']}", ""]
    if result["calcs"]:
        L += [f"| {T['name']} | {T['status']} | {T['from'].format(src=src)} | {T['to'].format(dst=dst)} | {T['why']} |", "| --- | --- | --- | --- | --- |"]
        cell = lambda x: "`" + " ".join(str(x).split()).replace("|", "\\|")[:220] + "`" if x else ""
        for c in sorted(result["calcs"], key=lambda c: (-LV[c["level"]], c["name"].lower())):
            why = " ".join(w[lang if lang in ("en", "pt") else "en"] for w in c["why"]).replace("|", "\\|")
            L.append(f"| {c['name']} | {T[c['level']]} | {cell(c['source'])} | {cell(c['target'])} | {why} |")
    else:
        L.append("-")
    L += ["", f"### {T['visuals']}", ""]
    if result["visuals"]:
        L += [f"| {T['page']} | {T['name']} | {T['status']} | {T['from'].format(src=src)} | {T['to'].format(dst=dst)} | {T['why']} |", "| --- | --- | --- | --- | --- | --- |"]
        for v in sorted(result["visuals"], key=lambda v: (v["page"].lower(), -LV[v["level"]], v["name"].lower())):
            why = " ".join(dict.fromkeys(w[lang if lang in ("en", "pt") else "en"] for w in v["why"])).replace("|", "\\|")
            L.append(f"| {v['page']} | {v['name']} | {T[v['level']]} | {v['from']} | {v['to']} | {why} |")
    else:
        L.append("-")
    if result.get("sql"):
        L += ["", "### " + ("SQL customizado, convertido para o novo banco" if lang == "pt" else "Custom SQL, converted for the new database"), ""]
        for x in result["sql"]:
            L += [f"#### {x['table']} ({DB_NAME.get(x['from'], x['from'])} → {DB_NAME.get(x['to'], x['to'])}): {T[x['level']]}", "", "```sql", x["target"] or x["source"], "```", ""]
            L += [f"- {f[lang if lang in ('en', 'pt') else 'en']}" for f in x["findings"] if f["level"] != "info"]
    L += ["", f"## {T['next']}", "", f"1. {T['open_pbi'] if result['target'] == 'powerbi' else T['open_tab']}", f"2. {T['n1']}", f"3. {T['n2']}", f"4. {T['n3']}", f"5. {T['n4']}", "",
          T["foot"].format(v=VERSION), ""]
    return "\n".join(L)


def attach_data(model, texts):
    """Text files handed over with the report (.csv) go to the tables that read them, so the result opens with its numbers."""
    by_name = {p.replace("\\", "/").rsplit("/", 1)[-1].lower(): t for p, t in texts.items() if p.lower().endswith(".csv")}
    for t in model["tables"]:
        s = t["src"]
        if s.get("cls") in ("textscan", "csv") and s.get("data") is None:
            text = by_name.get(re.split(r"[\\/]", s.get("file") or "")[-1].lower())
            if text is not None and len(text) <= 16 * 1024 * 1024:
                s["data"] = text


def convert_bi(files_json, options_json="{}"):
    files = json.loads(files_json) if isinstance(files_json, str) else files_json
    opts = json.loads(options_json) if isinstance(options_json, str) else (options_json or {})
    lang = opts.get("lang", "en")
    texts = {f["path"].replace("\\", "/"): f["text"] for f in files}
    twb = sorted(p for p in texts if p.lower().endswith((".twb", ".tds")))
    pbi = [p for p in texts if p.lower().endswith((".tmdl", ".bim"))]
    extra = []
    if twb:
        path = next((p for p in twb if p.lower().endswith(".twb")), twb[0])
        name = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        model = biread.read_tableau(texts[path], name)
        attach_data(model, texts)
        moved, sql_moved = move_database(model, opts.get("database"), lang)
        if len(twb) > 1:
            extra.append(biread.F("review", "source", f"{len(twb)} workbooks were dropped. Converted: {path}. Drop the others one at a time.",
                                  f"{len(twb)} pastas de trabalho foram soltas. Convertida: {path}. Solte as outras uma por vez."))
        plan, calcs, visuals, notes = tableau_to_powerbi(model)
        target = "powerbi"
        model_files, wnotes = biwrite.write_pbip(plan, with_report=False)
        full_files, _ = biwrite.write_pbip(plan, with_report=True)
    elif pbi:
        model = biread.read_powerbi(texts, opts.get("name") or "report")
        attach_data(model, texts)
        moved, sql_moved = move_database(model, opts.get("database"), lang)
        plan, calcs, visuals, notes = powerbi_to_tableau(model)
        target = "tableau"
        model_files, wnotes = biwrite.write_twb(json.loads(json.dumps(plan)), with_sheets=False)
        full_files, _ = biwrite.write_twb(plan, with_sheets=True)
    else:
        if any(p.lower().endswith(".pbix") for p in texts) or opts.get("saw_pbix"):
            raise ValueError("a .pbix file keeps its model in a closed binary format. In Power BI Desktop choose File > Save as > Power BI project (.pbip), then drop that folder here")
        raise ValueError("no Tableau workbook (.twb, .twbx) or Power BI project (.pbip folder) found in these files")
    notes = extra + moved + notes + wnotes
    # the same remark from two places is said once
    seen, uniq = set(), []
    for n in notes:
        if n["en"] not in seen:
            seen.add(n["en"])
            uniq.append(n)
    summary = summarize(model, calcs, visuals, uniq)
    result = {"engine": VERSION, "name": model["name"], "source": model["source"], "target": target, "summary": summary,
              "calcs": calcs, "visuals": visuals, "findings": uniq,
              "model": {"tables": [{"name": t["name"], "columns": len(t["columns"]), "source": t["src"].get("cls") or t["src"].get("kind") or "", "kind": t["src"].get("kind", "")} for t in model["tables"]],
                        "relationships": [{"from": f"{r['from'][0]}[{r['from'][1]}]", "to": f"{r['to'][0]}[{r['to'][1]}]"} for r in model["rels"]]},
              "pages": [{"name": p["name"], "items": len(p["items"])} for p in model["pages"]],
              "model_files": model_files, "full_files": full_files, "sql": sql_moved, "database": opts.get("database") or ""}
    result["executive"] = {"en": executive(result, "en"), "pt": executive(result, "pt")}
    result["report"] = {"en": report_markdown(result, "en"), "pt": report_markdown(result, "pt")}
    return json.dumps(result, ensure_ascii=False)


# ====================================================================== the database moves too
# Tableau and Power BI name the database by its connector; the SQL engine by its dialect.
DB_OF_CLS = {"sqlserver": "tsql", "azure_sqldb": "tsql", "azure_sql_dw": "tsql", "azure_synapse": "tsql", "postgres": "postgres", "mysql": "mysql",
             "oracle": "oracle", "snowflake": "snowflake", "bigquery": "bigquery", "redshift": "redshift", "databricks": "databricks",
             "teradata": "teradata", "athena": "athena"}
CLS_OF_DB = {"tsql": "sqlserver", "postgres": "postgres", "mysql": "mysql", "oracle": "oracle", "snowflake": "snowflake", "bigquery": "bigquery",
             "redshift": "redshift", "databricks": "databricks", "teradata": "teradata"}
DB_NAME = {"tsql": "SQL Server", "postgres": "PostgreSQL", "mysql": "MySQL", "oracle": "Oracle", "snowflake": "Snowflake", "bigquery": "BigQuery",
           "redshift": "Amazon Redshift", "databricks": "Databricks", "teradata": "Teradata", "athena": "Amazon Athena"}
_SQL_LV = {"error": "manual", "warning": "review"}
# how a database spells a column name written without quotes
FOLD = {"postgres": str.lower, "redshift": str.lower, "snowflake": str.upper, "oracle": str.upper}


def move_database(model, new_db, lang="en"):
    """The report moves to another tool and its data to another database: every connection is pointed at the
    new database, and custom SQL is converted by the Shiftproof SQL engine, with its findings. Returns
    (notes, sql) where sql lists each converted query for the report."""
    notes, out = [], []
    if not new_db:
        return notes, out
    if new_db not in CLS_OF_DB:
        raise ValueError(f"unknown database '{new_db}'. Use one of: {', '.join(sorted(CLS_OF_DB))}")
    moved = []
    for t in model["tables"]:
        s = t["src"]
        old = DB_OF_CLS.get(s.get("cls", ""))
        if not old or old == new_db and s.get("kind") != "sql":
            continue
        if s.get("kind") == "sql" and old != new_db:
            sql = s.get("sql") or ""
            if re.search(r"<\s*Parameters\.|\[Parameters\]", sql):
                notes.append(biread.F("manual", "source", f"'{t['name']}' custom SQL uses a Tableau parameter, so it was not converted to {DB_NAME[new_db]}: convert it in the SQL converter and put the parameter back.",
                                      f"O SQL customizado de '{t['name']}' usa um parâmetro do Tableau, então não foi convertido para {DB_NAME[new_db]}: converta no conversor de SQL e recoloque o parâmetro.", t["name"]))
                out.append({"table": t["name"], "from": old, "to": new_db, "source": sql, "target": "", "level": "manual", "findings": []})
            else:
                import shiftproof  # the SQL engine (sqlglot); loaded only when the database changes
                r = json.loads(shiftproof.convert(sql, json.dumps({"source": old, "target": new_db, "output": "sql", "limit": 0, "lang": lang})))
                items = r.get("items") or []
                it = items[0] if items else {"error": "empty", "findings": []}
                fs = [f for f in it.get("findings", []) if f.get("code") != "not_a_view"]
                if it.get("error") or len(items) != 1 or not (it.get("select_sql") or it.get("target_sql")):
                    lvl, target = "manual", ""
                else:
                    target = it.get("select_sql") or it.get("target_sql")
                    s["sql"] = target
                fold = FOLD.get(new_db)
                names = [c.get("source") or c["name"] for c in t["columns"]]
                off = [n for n in names if fold and fold(n) != n and FOLD.get(old) != fold and f'"{n}"' not in target]
                if off:
                    fs.append({"level": "warning", "code": "bi_case", "en": f"{DB_NAME[new_db]} returns unquoted column names in {'lower' if fold is str.lower else 'upper'} case, and the report reads columns by name ({', '.join(off[:4])}): quote them in the query (AS \"{off[0]}\") or rename the fields.",
                               "pt": f"{DB_NAME[new_db]} devolve nomes de coluna sem aspas em {'minúsculas' if fold is str.lower else 'maiúsculas'}, e o relatório lê as colunas pelo nome ({', '.join(off[:4])}): coloque aspas na consulta (AS \"{off[0]}\") ou renomeie os campos."})
                lvl = worst(_SQL_LV.get(f["level"], "auto") for f in fs) if target else "manual"
                out.append({"table": t["name"], "from": old, "to": new_db, "source": sql, "target": target, "level": lvl, "findings": fs})
                if lvl == "manual":
                    notes.append(biread.F("manual", "source", f"'{t['name']}' custom SQL could not be converted to {DB_NAME[new_db]} as a whole: it was kept as it was. Open it in the SQL converter.",
                                          f"O SQL customizado de '{t['name']}' não pôde ser convertido inteiro para {DB_NAME[new_db]}: ficou como estava. Abra no conversor de SQL.", t["name"]))
                else:
                    fixed = sum(1 for f in fs if f["level"] == "fixed")
                    checks = [f for f in fs if _SQL_LV.get(f["level"])]
                    en = f"'{t['name']}' custom SQL was converted from {DB_NAME[old]} to {DB_NAME[new_db]} by the Shiftproof SQL engine" + (f" ({fixed} difference(s) fixed)." if fixed else ".")
                    pt = f"O SQL customizado de '{t['name']}' foi convertido de {DB_NAME[old]} para {DB_NAME[new_db]} pelo motor de SQL do Shiftproof" + (f" ({fixed} diferença(s) corrigida(s))." if fixed else ".")
                    if checks:
                        en += " Check: " + " ".join(f["en"] for f in checks[:4])
                        pt += " Confira: " + " ".join(f["pt"] for f in checks[:4])
                    notes.append(biread.F("review" if checks else "auto", "source", en, pt, t["name"]))
        s["moved_from"] = s.get("cls")
        s["cls"] = CLS_OF_DB[new_db]
        for k in ("server", "port", "warehouse", "http_path"):
            s.pop(k, None)
        moved.append(t["name"])
    if moved:
        notes.append(biread.F("review", "source", f"{len(moved)} table(s) now read from {DB_NAME[new_db]} ({', '.join(moved[:6])}). Fill in the server of the new database (and the warehouse or HTTP path where it asks), and check that schema, table and column names are the same there" + (f" ({DB_NAME[new_db]} stores unquoted names in {'lower' if FOLD[new_db] is str.lower else 'upper'} case)." if new_db in FOLD else "."),
                              f"{len(moved)} tabela(s) agora leem de {DB_NAME[new_db]} ({', '.join(moved[:6])}). Preencha o servidor do novo banco (e o warehouse ou caminho HTTP onde pedir) e confira se os nomes de schema, tabela e coluna são os mesmos lá" + (f" ({DB_NAME[new_db]} guarda nomes sem aspas em {'minúsculas' if FOLD[new_db] is str.lower else 'maiúsculas'})." if new_db in FOLD else ".")))
    return notes, out


# ====================================================================== proving the numbers
def _num(s):
    """'1,234.50', '1.234,50', '(12)', '12%', '$ 3' -> float, or None when it is not a number."""
    t = str(s).strip()
    if not t:
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()").replace("−", "-").replace(" ", "").replace(" ", "")
    pct = t.endswith("%")
    t = re.sub(r"^[^\d\-+.,]+|[^\d.,]+$", "", t)
    if not re.fullmatch(r"[-+]?[\d.,]*\d[\d.,]*", t or "x"):
        return None
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif "," in t:
        parts = t.split(",")
        t = t.replace(",", "") if (len(parts) > 2 or (len(parts[-1]) == 3 and len(parts[0].lstrip("-+")) <= 3)) else t.replace(",", ".")
    elif t.count(".") > 1:
        t = t.replace(".", "")
    try:
        v = float(t)
    except ValueError:
        return None
    if pct:
        v /= 100.0
    return -v if neg else v


def _read_export(text):
    text = text.lstrip("﻿")
    first = text.split("\n", 1)[0]
    delim = "\t" if first.count("\t") > max(first.count(","), first.count(";")) else (";" if first.count(";") > first.count(",") else ",")
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in r)]
    if not rows:
        return [], []
    head = [h.strip() for h in rows[0]]
    return head, [r + [""] * (len(head) - len(r)) for r in rows[1:]]


def _norm(h):
    h = re.sub(r"^(sum|avg|average|count|min|max|median|soma|média|media|contagem)\s*(of|de)?\s*[\(\s]", "", h.strip().lower())
    return re.sub(r"[^a-z0-9]+", "", h)


def compare_exports(a_text, b_text, options_json="{}"):
    """Two exports of the same visual. Columns are paired by name (or by position when names differ), rows by their text columns."""
    opts = json.loads(options_json) if isinstance(options_json, str) else (options_json or {})
    tol = float(opts.get("tolerance", 0.005))
    ha, ra = _read_export(a_text)
    hb, rb = _read_export(b_text)
    if not ha or not hb:
        return json.dumps({"ok": False, "error": "one of the files is empty"})

    def numeric(rows, i):
        vals = [r[i] for r in rows if r[i].strip()]
        return bool(vals) and sum(1 for v in vals if _num(v) is not None) >= 0.9 * len(vals)

    na = [numeric(ra, i) for i in range(len(ha))]
    nb = [numeric(rb, i) for i in range(len(hb))]
    pairs, used = [], set()
    for i, h in enumerate(ha):
        j = next((j for j, g in enumerate(hb) if j not in used and _norm(g) == _norm(h) and na[i] == nb[j]), None)
        if j is not None:
            pairs.append((i, j))
            used.add(j)
    # what is left is paired in order, text with text and number with number
    for want in (False, True):
        la = [i for i in range(len(ha)) if na[i] == want and i not in [p[0] for p in pairs]]
        lb = [j for j in range(len(hb)) if nb[j] == want and j not in used]
        for i, j in zip(la, lb):
            pairs.append((i, j))
            used.add(j)
    pairs.sort()
    keys = [(i, j) for i, j in pairs if not na[i]]
    nums = [(i, j) for i, j in pairs if na[i]]
    unpaired = [ha[i] for i in range(len(ha)) if i not in [p[0] for p in pairs]] + [hb[j] for j in range(len(hb)) if j not in used]
    if not nums:
        return json.dumps({"ok": False, "error": "no number column could be paired between the two files"})
    kn = lambda v: re.sub(r"\s+", " ", v.strip().lower())

    def index(rows, cols):
        d = {}
        for r in rows:
            k = tuple(kn(r[c]) for c in cols)
            acc = d.setdefault(k, {"raw": [r[c] for c in cols], "vals": {}, "n": 0})
            acc["n"] += 1
            for c in range(len(r)):
                v = _num(r[c])
                if v is not None:
                    acc["vals"][c] = acc["vals"].get(c, 0.0) + v
        return d

    A, B = index(ra, [i for i, _ in keys]), index(rb, [j for _, j in keys])
    diffs, matched = [], 0
    only_a = [A[k]["raw"] for k in A if k not in B]
    only_b = [B[k]["raw"] for k in B if k not in A]
    for k in A:
        if k not in B:
            continue
        row_ok = True
        for i, j in nums:
            va, vb = A[k]["vals"].get(i), B[k]["vals"].get(j)
            if va is None and vb is None:
                continue
            if va is None or vb is None or abs(va - vb) > tol * max(1.0, abs(va), abs(vb)):
                row_ok = False
                if len(diffs) < 200:
                    diffs.append({"key": A[k]["raw"], "column": ha[i], "a": va, "b": vb})
        matched += row_ok
    totals = []
    for i, j in nums:
        ta = sum(v["vals"].get(i, 0.0) for v in A.values())
        tb_ = sum(v["vals"].get(j, 0.0) for v in B.values())
        totals.append({"a_name": ha[i], "b_name": hb[j], "a": ta, "b": tb_, "same": abs(ta - tb_) <= tol * max(1.0, abs(ta), abs(tb_))})
    same = not diffs and not only_a and not only_b
    return json.dumps({"ok": True, "same": same, "rows_a": len(A), "rows_b": len(B), "matched": matched, "different": len({tuple(d["key"]) for d in diffs}),
                       "only_a": only_a[:50], "only_b": only_b[:50], "n_only_a": len(only_a), "n_only_b": len(only_b), "diffs": diffs[:100],
                       "keys": [{"a": ha[i], "b": hb[j]} for i, j in keys], "totals": totals, "unpaired": unpaired, "tolerance": tol}, ensure_ascii=False)


def meta():
    return json.dumps({"version": VERSION})

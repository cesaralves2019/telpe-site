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
    # ---- parameters: one measure each, in a Parameters folder
    for p in model["params"]:
        info = fmap[("Parameters", p["id"])]
        info["out"] = _uniq(info["out"], measure_names)
        r = bf.tableau_to_dax(p["value"] or "0", {}, first_table)
        tables[first_table]["measures"].append({"name": info["out"], "dax": r["dax"], "folder": "Parameters",
                                                "desc": "Tableau parameter. People change it on the dashboard in Tableau: make it a what-if parameter or a slicer table if they still need to."})
    if model["params"]:
        notes.append(biread.F("review", "calc", f"{len(model['params'])} parameter(s) became fixed measures in a Parameters folder. If people change them on the dashboard, turn each into a what-if parameter or a slicer.",
                              f"{len(model['params'])} parâmetro(s) viraram medidas fixas numa pasta Parameters. Se as pessoas alteram no dashboard, transforme cada um em parâmetro hipotético ou segmentação."))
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
    pretty_names = {k[1]: v["out"] for k, v in fmap.items()}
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
    for t in model["tables"]:
        if t["src"].get("kind") == "sql":
            sql = t["src"].get("sql", "")
            lvl = "manual" if "[Parameters]" in sql or re.search(r"<\s*Parameters\.", sql) else "review"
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
            return {"table": first_table, "name": info["out"], "measure": True}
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
    plan = {"name": model["name"], "tables": model["tables"], "rels": rels, "pages": pages}
    return plan, out_calcs, out_visuals, notes


# ====================================================================== Power BI -> Tableau
def powerbi_to_tableau(model):
    notes = list(model["findings"])
    if not model["tables"]:
        raise ValueError("the project has no table to convert")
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
        if t["name"] in kept and t["src"].get("kind") == "sql":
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
    plan = {"name": model["name"], "ds": model["name"], "tables": tables, "rels": rels, "calcs": calcs, "sheets": sheets, "dashboards": dashboards}
    return plan, out_calcs, out_visuals, notes


# ====================================================================== the assessment
HOURS = {"calc": {"review": 0.25, "manual": 1.0}, "visual": {"review": 0.3, "manual": 1.5}, "note": {"review": 0.25, "manual": 1.0}}
TXT = {
    "en": {"title": "BI migration assessment", "exec": "Summary", "what": "What was converted", "model": "Data model", "calcs": "Calculations", "visuals": "Visuals and pages",
           "person": "What needs a person", "detail": "Detail", "next": "Next steps", "auto": "Converted", "review": "Check", "manual": "Rebuild",
           "tables": "tables", "columns": "columns", "rels": "relationships", "name": "Name", "kind": "Kind", "status": "Status", "from": "In {src}", "to": "In {dst}",
           "why": "Why", "page": "Page", "none": "Nothing. Everything was converted automatically.",
           "verdict_hi": "Most of this report moves on its own. Plan a short review, then prove the numbers.",
           "verdict_mid": "The data model and the simple charts move on their own. A person needs to finish the rest: it is listed below with the reason.",
           "verdict_lo": "This report leans on features the other tool does not have. Expect real rebuild work: the list below says where.",
           "lead": "{name}, from {src} to {dst}, is {pct}% ready. Of {total} items, {auto} were converted automatically, {review} need a check and {manual} need to be rebuilt by a person. Estimated effort to finish: about {hours} hours.",
           "n1": "Open the converted file and connect it to the data (the connection is written; the password is not).",
           "n2": "Go through the items marked Check, then the ones marked Rebuild. The original formula is next to each one.",
           "n3": "Prove it: export the same visual from both tools and compare the two files with Shiftproof. Same numbers mean the same answer.",
           "n4": "Only then switch people over.",
           "open_pbi": "Open the .pbip file in Power BI Desktop (File > Open). Enable 'Power BI Project (.pbip) save option' under preview features if your version asks for it.",
           "open_tab": "Open the .twb file in Tableau Desktop 2024.2 or later and sign in to the data source when asked.",
           "areas": {"source": "Data sources", "model": "Data model", "calc": "Calculations", "visual": "Visuals", "interaction": "Interactivity", "security": "Security"},
           "foot": "Made by Shiftproof BI {v}. The files were read on this device and never uploaded."},
    "pt": {"title": "Avaliação de migração de BI", "exec": "Resumo", "what": "O que foi convertido", "model": "Modelo de dados", "calcs": "Cálculos", "visuals": "Visuais e páginas",
           "person": "O que precisa de uma pessoa", "detail": "Detalhe", "next": "Próximos passos", "auto": "Convertido", "review": "Conferir", "manual": "Refazer",
           "tables": "tabelas", "columns": "colunas", "rels": "relações", "name": "Nome", "kind": "Tipo", "status": "Situação", "from": "No {src}", "to": "No {dst}",
           "why": "Motivo", "page": "Página", "none": "Nada. Tudo foi convertido automaticamente.",
           "verdict_hi": "A maior parte deste relatório migra sozinha. Planeje uma revisão curta e depois prove os números.",
           "verdict_mid": "O modelo de dados e os gráficos simples migram sozinhos. O restante precisa de uma pessoa: está listado abaixo com o motivo.",
           "verdict_lo": "Este relatório depende de recursos que a outra ferramenta não tem. Espere trabalho real de reconstrução: a lista abaixo mostra onde.",
           "lead": "{name}, de {src} para {dst}, está {pct}% pronto. De {total} itens, {auto} foram convertidos automaticamente, {review} precisam de conferência e {manual} precisam ser refeitos por uma pessoa. Esforço estimado para terminar: cerca de {hours} horas.",
           "n1": "Abra o arquivo convertido e conecte aos dados (a conexão vai escrita; a senha não).",
           "n2": "Passe pelos itens marcados como Conferir e depois pelos marcados como Refazer. A fórmula original está ao lado de cada um.",
           "n3": "Prove: exporte o mesmo visual das duas ferramentas e compare os dois arquivos no Shiftproof. Números iguais significam a mesma resposta.",
           "n4": "Só então mude as pessoas de ferramenta.",
           "open_pbi": "Abra o arquivo .pbip no Power BI Desktop (Arquivo > Abrir). Ative a opção de salvar como Projeto do Power BI (.pbip) nos recursos de visualização se a sua versão pedir.",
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
    L += ["", f"## {T['next']}", "", f"1. {T['open_pbi'] if result['target'] == 'powerbi' else T['open_tab']}", f"2. {T['n1']}", f"3. {T['n2']}", f"4. {T['n3']}", f"5. {T['n4']}", "",
          T["foot"].format(v=VERSION), ""]
    return "\n".join(L)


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
        if len(twb) > 1:
            extra.append(biread.F("review", "source", f"{len(twb)} workbooks were dropped. Converted: {path}. Drop the others one at a time.",
                                  f"{len(twb)} pastas de trabalho foram soltas. Convertida: {path}. Solte as outras uma por vez."))
        plan, calcs, visuals, notes = tableau_to_powerbi(model)
        target = "powerbi"
        model_files, wnotes = biwrite.write_pbip(plan, with_report=False)
        full_files, _ = biwrite.write_pbip(plan, with_report=True)
    elif pbi:
        model = biread.read_powerbi(texts, opts.get("name") or "report")
        plan, calcs, visuals, notes = powerbi_to_tableau(model)
        target = "tableau"
        model_files, wnotes = biwrite.write_twb(json.loads(json.dumps(plan)), with_sheets=False)
        full_files, _ = biwrite.write_twb(plan, with_sheets=True)
    else:
        if any(p.lower().endswith(".pbix") for p in texts) or opts.get("saw_pbix"):
            raise ValueError("a .pbix file keeps its model in a closed binary format. In Power BI Desktop choose File > Save as > Power BI project (.pbip), then drop that folder here")
        raise ValueError("no Tableau workbook (.twb, .twbx) or Power BI project (.pbip folder) found in these files")
    notes = extra + notes + wnotes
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
              "model_files": model_files, "full_files": full_files}
    result["executive"] = {"en": executive(result, "en"), "pt": executive(result, "pt")}
    result["report"] = {"en": report_markdown(result, "en"), "pt": report_markdown(result, "pt")}
    return json.dumps(result, ensure_ascii=False)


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

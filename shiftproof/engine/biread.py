"""Shiftproof BI readers: a Tableau workbook (.twb, the XML inside a .twbx) or a Power BI project
(PBIP: TMDL or model.bim for the model, PBIR or the legacy report.json for the report) read into one
neutral model. Nothing here writes or converts: see bi.py and biwrite.py.

The neutral model:
  name, source ("tableau" | "powerbi")
  tables   [{name, columns: [{name, source, type, hidden, geo, format}], src: {...}}]
  rels     [{from: (table, column), to: (table, column), active, both, note}]
  calcs    [{id, name, formula, table, measure (None = decide from the formula), format, hidden, column}]
  params   [{id, name, type, value}]
  sheets   [{name, kind, raw (the type's own name in the source tool), shelves: {role: [field use]}, filters, notes}]
  pages    [{name, w, h, items: [{kind, ref, x, y, w, h}]}]          x, y, w, h are fractions of the page
  findings [{level, area, en, pt}]
A field use is {field, table, agg, date, measure}.
"""
from __future__ import annotations

import base64
import json
import re
import zlib
import xml.etree.ElementTree as ET


def F(level, area, en, pt, where=""):
    return {"level": level, "area": area, "en": en, "pt": pt, "where": where}


def _unb(s):
    """[Name] -> Name (with ]] unescaped)."""
    s = (s or "").strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return s.replace("]]", "]")


# ====================================================================== Tableau
T_TYPES = {"string": "string", "integer": "integer", "real": "real", "date": "date", "datetime": "datetime", "boolean": "boolean"}
T_GEO = {"[Country].[ISO3166_2]": "Country", "[Country].[Name]": "Country", "[State].[Name]": "StateOrProvince", "[City].[Name]": "City",
         "[ZipCode].[Name]": "PostalCode", "[County].[Name]": "County", "[Geographical].[Latitude]": "Latitude", "[Geographical].[Longitude]": "Longitude"}
# column-instance derivations
T_AGG = {"Sum": "sum", "Avg": "avg", "Count": "count", "CountD": "countd", "Min": "min", "Max": "max", "Median": "median",
         "Stdev": "stdev", "StdevP": "stdevp", "Var": "var", "VarP": "varp", "Attribute": "attr"}
T_DATE = {"Year": "year", "Quarter": "quarter", "Month": "month", "Day": "day", "Week": "week", "Weekday": "weekday", "Hour": "hour",
          "Year-Trunc": "tyear", "Quarter-Trunc": "tquarter", "Month-Trunc": "tmonth", "Week-Trunc": "tweek", "Day-Trunc": "tday",
          "MY": "tmonth", "MDY": "tday"}
_REF = re.compile(r"\[((?:[^\]]|\]\])*)\]\.\[((?:[^\]]|\]\])*)\]")


def _conn_info(c):
    """One <connection> element -> a plain dict of where the data lives."""
    a = c.attrib
    return {"cls": a.get("class", ""), "server": a.get("server", ""), "port": a.get("port", ""), "db": a.get("dbname", ""),
            "schema": a.get("schema", ""), "warehouse": a.get("warehouse", ""), "file": a.get("filename", ""),
            "dir": a.get("directory", ""), "project": a.get("CATALOG", "") or a.get("project", ""),
            "http_path": a.get("v-http-path", "") or a.get("http_path", "")}


def _relation_tables(rel, conns, default_conn, out, joins):
    """Walk a <relation> tree: tables and custom SQL become tables, joins become join records."""
    typ = rel.attrib.get("type")
    if typ in ("table", "text", "stored-proc"):
        name = rel.attrib.get("name") or "Table"
        conn = dict(conns.get(rel.attrib.get("connection"), default_conn) or {})
        src = {"kind": "table", **conn}
        if typ == "text":
            src["kind"] = "sql"
            src["sql"] = (rel.text or "").replace("<<", "<").replace(">>", ">").strip()
        elif typ == "stored-proc":
            src["kind"] = "unknown"
            src["note"] = "stored procedure " + rel.attrib.get("name", "")
        else:
            parts = [_unb(p) for p in re.findall(r"\[(?:[^\]]|\]\])*\]", rel.attrib.get("table", ""))]
            if len(parts) >= 3:
                src["db"], src["schema"], src["table"] = parts[-3], parts[-2], parts[-1]
            elif len(parts) == 2:
                src["schema"], src["table"] = parts
            elif parts:
                src["table"] = parts[0]
            else:
                src["table"] = rel.attrib.get("table", name)
        cols = []
        for col in rel.findall("./columns/column"):
            cols.append({"name": col.attrib.get("name", ""), "source": col.attrib.get("name", ""), "type": T_TYPES.get(col.attrib.get("datatype"), "string")})
        out.append({"name": name, "columns": cols, "src": src})
        return [name]
    names = []
    if typ in ("join", "collection", "union"):
        kids = [k for k in rel if k.tag.endswith("relation")]
        sides = [_relation_tables(k, conns, default_conn, out, joins) for k in kids]
        for s in sides:
            names += s
        if typ == "join":
            for clause in rel.findall("./clause"):
                for eq in clause.iter("expression"):
                    if eq.attrib.get("op") == "=":
                        ops = [e.attrib.get("op", "") for e in eq.findall("./expression")]
                        if len(ops) == 2 and all(_REF.fullmatch(o.strip()) for o in ops):
                            (t1, c1), (t2, c2) = [(_unb("[" + m.group(1) + "]"), _unb("[" + m.group(2) + "]")) for m in (_REF.fullmatch(o.strip()) for o in ops)]
                            joins.append({"from": (t1, c1), "to": (t2, c2), "join": rel.attrib.get("join", "inner")})
        if typ == "union":
            joins.append({"union": names})
    return names


def _tableau_datasource(ds, model, fieldmap, dsname):
    """One <datasource>: tables, columns, relationships, calculations. fieldmap gets [internal name] -> info."""
    cap = ds.attrib.get("caption") or ds.attrib.get("name") or "Data"
    top = ds.find("./connection")
    if top is None:
        return
    conns = {}
    for nc in top.findall("./named-connections/named-connection"):
        c = nc.find("./connection")
        if c is not None:
            conns[nc.attrib.get("name")] = _conn_info(c)
    default_conn = _conn_info(top) if top.attrib.get("class") != "federated" else (next(iter(conns.values())) if conns else {})
    tables, joins = [], []
    # the logical layer (object graph) wins when present; else the physical relation tree
    objects = ds.findall("./object-graph/objects/object") or [o for o in ds.iter() if o.tag.endswith("object") and o.find("./properties") is not None]
    obj_table = {}
    if objects:
        for o in objects:
            props = [p for p in o.findall("./properties") if p.attrib.get("context", "") == ""] or o.findall("./properties")
            rel = None
            for p in props:
                rel = next((k for k in p if k.tag.endswith("relation")), None)
                if rel is not None:
                    break
            if rel is None:
                continue
            before = len(tables)
            names = _relation_tables(rel, conns, default_conn, tables, joins)
            # a logical table made of joined physical tables keeps its physical tables; the object id maps to the first
            obj_table[o.attrib.get("id")] = names[0] if names else None
            if len(tables) - before == 1 and o.attrib.get("caption"):
                tables[-1]["caption"] = o.attrib["caption"]
    else:
        rel = next((k for k in top if k.tag.endswith("relation")), None)
        if rel is not None:
            _relation_tables(rel, conns, default_conn, tables, joins)
    if not tables:
        tables.append({"name": cap, "columns": [], "src": {"kind": "unknown", **default_conn}})
    by_name = {t["name"]: t for t in tables}
    # published data source: the tables live on Tableau Server, not in this file
    if top.attrib.get("class") == "sqlproxy":
        model["findings"].append(F("manual", "source", f"Data source '{cap}' is published on Tableau Server: this file does not hold its tables or connection. Download the data source (.tdsx) and convert it together.",
                                   f"A fonte de dados '{cap}' está publicada no Tableau Server: este arquivo não traz as tabelas nem a conexão. Baixe a fonte (.tdsx) e converta junto.", cap))
    # columns: metadata records say which table each field comes from and its real name
    seen = set()
    for mr in top.findall("./metadata-records/metadata-record"):
        if mr.attrib.get("class") != "column":
            continue
        local = _unb(mr.findtext("local-name") or "")
        if local.startswith(":"):
            continue
        remote = mr.findtext("remote-name") or local
        parent = _unb(mr.findtext("parent-name") or "")
        typ = T_TYPES.get(mr.findtext("local-type") or "", "string")
        t = by_name.get(parent) or (tables[0] if len(tables) == 1 else None)
        if not t or not local or local in seen:
            continue
        seen.add(local)
        col = next((c for c in t["columns"] if c["name"] == remote), None)
        if col is None:
            col = {"name": remote, "source": remote, "type": typ}
            t["columns"].append(col)
        col["type"] = typ
        col["local"] = local
    for t in tables:
        for c in t["columns"]:
            c.setdefault("local", c["name"])
    # explicit map of local names to table columns
    for m in top.findall("./cols/map"):
        mm = _REF.fullmatch(m.attrib.get("value", "").strip())
        if mm:
            t = by_name.get(_unb("[" + mm.group(1) + "]"))
            cname = _unb("[" + mm.group(2) + "]")
            if t:
                col = next((c for c in t["columns"] if c["name"] == cname), None)
                if col is None:
                    col = {"name": cname, "source": cname, "type": "string"}
                    t["columns"].append(col)
                col["local"] = _unb(m.attrib.get("key", ""))
    local_of = {}
    for t in tables:
        for c in t["columns"]:
            local_of[c["local"]] = (t, c)
    # <column> elements: captions, roles, calculations, and fields that have no metadata record
    calc_cols = []
    for col in ds.findall("./column"):
        internal = _unb(col.attrib.get("name", ""))
        if internal.startswith(("__tableau_internal_object_id__", ":")) or internal == "Multiple Values" or col.attrib.get("datatype") == "table":
            continue
        calc = col.find("./calculation")
        caption = col.attrib.get("caption") or internal
        if calc is not None and calc.attrib.get("class") == "tableau" and internal in local_of and calc.attrib.get("formula", "").strip() == "1":
            calc = None
        if calc is not None and calc.attrib.get("class") == "tableau":
            calc_cols.append((internal, caption, col, calc.attrib.get("formula", "")))
            continue
        if calc is not None:
            # bins and groups are fields Tableau computes; they are listed for the person to rebuild
            kind = calc.attrib.get("class")
            model["findings"].append(F("manual", "calc", f"'{caption}' is a Tableau {kind} field (bins/groups): rebuild it as a grouping in the target tool.",
                                       f"'{caption}' é um campo do tipo {kind} do Tableau (bins/grupos): refaça como um agrupamento na ferramenta de destino.", caption))
            fieldmap[(dsname, internal)] = {"table": tables[0]["name"], "out": caption, "kind": "missing", "type": "string"}
            continue
        hit = local_of.get(internal)
        if hit is None and len(tables) >= 1:
            # declared on the datasource without a metadata record: it belongs to the only (or first) table
            t = tables[0]
            c = {"name": internal, "source": internal, "local": internal, "type": T_TYPES.get(col.attrib.get("datatype"), "string")}
            t["columns"].append(c)
            local_of[internal] = (t, c)
            hit = (t, c)
        t, c = hit
        if col.attrib.get("caption"):
            c["caption"] = col.attrib["caption"]
        if col.attrib.get("hidden") == "true":
            c["hidden"] = True
        if col.attrib.get("semantic-role") in T_GEO:
            c["geo"] = T_GEO[col.attrib["semantic-role"]]
        if col.attrib.get("default-format"):
            c["tformat"] = col.attrib["default-format"]
        c["role"] = col.attrib.get("role", "")
    # final column names: the caption (what people see) or the local name; unique inside the table
    for t in tables:
        used = set()
        for c in t["columns"]:
            shown = c.get("caption") or c["local"]
            # Tableau adds " (Table)" to tell two same-named columns apart; inside its own table the plain name is enough
            suffix = f" ({t['name']})"
            if shown.endswith(suffix) and shown[: -len(suffix)] == c["name"]:
                shown = c["name"]
            base, k = shown, 2
            while shown.lower() in used:
                shown = f"{base} {k}"
                k += 1
            used.add(shown.lower())
            fieldmap[(dsname, c["local"])] = {"table": t["name"], "out": shown, "kind": "column", "type": c["type"]}
            c["source"] = c["name"]
            c["name"] = shown
    for t in tables:
        t["ds"] = cap
        model["tables"].append(t)
    # relationships between logical tables
    for r in ds.findall("./object-graph/relationships/relationship") + [r for r in ds.iter() if r.tag.endswith("relationship") and r.find("./first-end-point") is not None and r not in ds.findall("./object-graph/relationships/relationship")]:
        eq = r.find("./expression")
        a, b = r.find("./first-end-point"), r.find("./second-end-point")
        if eq is None or a is None or b is None:
            continue
        pairs = [eq] if eq.attrib.get("op") == "=" else [e for e in eq.iter("expression") if e.attrib.get("op") == "="]
        if len(pairs) > 1:
            model["findings"].append(F("review", "model", "A relationship uses more than one column pair. Power BI relationships take one pair: the first was kept, add a combined key for the rest.",
                                       "Uma relação usa mais de um par de colunas. No Power BI a relação aceita um par: o primeiro foi mantido, crie uma chave combinada para o restante."))
        for p in pairs[:1]:
            ops = [_unb(e.attrib.get("op", "")) for e in p.findall("./expression")]
            if len(ops) != 2 or ops[0] not in local_of or ops[1] not in local_of:
                model["findings"].append(F("manual", "model", "A relationship built on a calculation could not be carried: create it by hand.",
                                           "Uma relação baseada em cálculo não pôde ser levada: crie à mão."))
                continue
            (t1, c1), (t2, c2) = local_of[ops[0]], local_of[ops[1]]
            unique1 = bool(a.attrib.get("unique-key")) and a.attrib.get("unique-key") != "false"
            rel = {"from": (t1["name"], c1["name"]), "to": (t2["name"], c2["name"]), "active": True, "both": False, "guess": True}
            if unique1:
                rel["from"], rel["to"] = rel["to"], rel["from"]
                rel["guess"] = False
            model["rels"].append(rel)
    for j in joins:
        if "union" in j:
            model["findings"].append(F("manual", "model", f"Tables {', '.join(j['union'])} are a union in Tableau. In Power BI append them in Power Query.",
                                       f"As tabelas {', '.join(j['union'])} são uma união no Tableau. No Power BI, acrescente-as no Power Query."))
            continue
        t1, t2 = by_name.get(j["from"][0]), by_name.get(j["to"][0])
        if not t1 or not t2:
            continue
        c1 = next((c for c in t1["columns"] if c["source"] == j["from"][1]), None)
        c2 = next((c for c in t2["columns"] if c["source"] == j["to"][1]), None)
        if c1 and c2:
            model["rels"].append({"from": (t1["name"], c1["name"]), "to": (t2["name"], c2["name"]), "active": True, "both": False, "guess": True, "join": j["join"]})
    # calculations (their formulas are translated later, once every field of every data source is known)
    main = tables[0]["name"]
    model.setdefault("_ds_first", {})[dsname] = main
    for internal, caption, col, formula in calc_cols:
        is_param = ds.attrib.get("name") == "Parameters"
        if is_param:
            continue
        fieldmap[(dsname, internal)] = {"table": main, "out": caption, "kind": "calc", "type": T_TYPES.get(col.attrib.get("datatype"), "real"),
                                        "role": col.attrib.get("role", "")}
        model["calcs"].append({"id": internal, "ds": dsname, "name": caption, "formula": formula, "table": main, "measure": None,
                               "role": col.attrib.get("role", ""), "tformat": col.attrib.get("default-format", ""),
                               "hidden": col.attrib.get("hidden") == "true", "type": T_TYPES.get(col.attrib.get("datatype"), "real")})
    # sets, groups, hierarchies, user filters: named, so the report can say what needs a person
    for g in ds.findall("./group"):
        nm = g.attrib.get("caption") or _unb(g.attrib.get("name", ""))
        if nm.startswith(("Action (", "Exclusions (", "Tooltip (", "[Action (", "[Exclusions (", "[Tooltip (")):
            continue          # made by dashboard actions and "exclude" clicks, not by a person
        builder = " ".join(v for k, v in g.attrib.items() if k.endswith("ui-builder"))
        formula = " ".join(gf.attrib.get("expression", "") for gf in g.iter("groupfilter"))
        rule = _user_filter(g, nm, dsname) if ("user" in builder or re.search(r"USERNAME|ISMEMBEROF|FULLNAME|USERDOMAIN", formula)) else None
        if rule:
            model.setdefault("rls", []).append(rule)
        elif "user" in builder or re.search(r"USERNAME|ISMEMBEROF|FULLNAME|USERDOMAIN", formula):
            model["findings"].append(F("manual", "security", f"User filter '{nm}' is row-level security. Rebuild it as a role in Power BI and test the row counts per person.",
                                       f"O filtro de usuário '{nm}' é segurança por linha. Refaça como um papel no Power BI e teste a contagem de linhas por pessoa.", nm))
        else:
            model["findings"].append(F("manual", "calc", f"Set or group '{nm}': Power BI has no sets. Rebuild it as a calculated column (member / not member) or a grouping.",
                                       f"Conjunto ou grupo '{nm}': o Power BI não tem conjuntos. Refaça como coluna calculada (pertence / não pertence) ou agrupamento.", nm))
    dp = ds.findall("./drill-paths/drill-path")
    if dp:
        model["hierarchies"] = model.get("hierarchies", []) + [{"name": d.attrib.get("name", ""), "levels": [_unb(f.text or "") for f in d.findall("./field")], "ds": dsname} for d in dp]
    ex = ds.find("./extract")
    if ex is not None and ex.attrib.get("enabled") == "true":
        model["extracts"] = model.get("extracts", 0) + 1


def _user_filter(g, nm, dsname):
    """A Tableau user filter -> {name, ds, rules: [{who (a Tableau formula about the user), level, members}]}.
    Each <groupfilter function='filter' expression=...> says who sees the members under it. None when the
    shape is not that one (the caller then lists the filter for a person)."""
    rules = []
    for gf in g.iter("groupfilter"):
        if gf.attrib.get("function") != "filter" or not gf.attrib.get("expression"):
            continue
        members, level, every = [], gf.attrib.get("level", ""), False
        for sub in gf.iter("groupfilter"):
            if sub is gf:
                continue
            fn = sub.attrib.get("function")
            if fn == "member":
                level = level or sub.attrib.get("level", "")
                members.append(sub.attrib.get("member", ""))
            elif fn == "level-members":
                level, every = level or sub.attrib.get("level", ""), True
            elif fn not in ("union",):
                return None
        if not level:
            return None
        rules.append({"who": gf.attrib["expression"], "level": _unb(level), "members": None if every else members})
    if not rules or len({r["level"] for r in rules}) != 1:
        return None
    return {"name": nm, "ds": dsname, "rules": rules}


def _tableau_params(ds, model, fieldmap):
    for col in ds.findall("./column"):
        internal = _unb(col.attrib.get("name", ""))
        caption = col.attrib.get("caption") or internal
        value = col.attrib.get("value", "")
        calc = col.find("./calculation")
        if not value and calc is not None:
            value = calc.attrib.get("formula", "")
        typ = T_TYPES.get(col.attrib.get("datatype"), "string")
        prm = {"id": internal, "name": caption, "type": typ, "value": value, "domain": col.attrib.get("param-domain-type", "any"),
               "format": col.attrib.get("default-format", "")}
        rg = col.find("./range")
        if rg is not None:
            prm["range"] = {k: rg.attrib.get(k) for k in ("min", "max", "granularity") if rg.attrib.get(k) not in (None, "")}
        members = [m.attrib.get("value", "") for m in col.findall("./members/member")]
        if members:
            prm["list"] = members
        model["params"].append(prm)
        fieldmap[("Parameters", internal)] = {"table": "Parameters", "out": caption, "kind": "param", "type": typ}


def _instances(view):
    """column-instance definitions of a worksheet: {(datasource, instance name): {field, agg, date, quantitative}}."""
    out = {}
    for dep in view.findall("./datasource-dependencies"):
        dsn = dep.attrib.get("datasource", "")
        for ci in dep.findall("./column-instance"):
            der = ci.attrib.get("derivation", "None")
            out[(dsn, _unb(ci.attrib.get("name", "")))] = {
                "ds": dsn, "field": _unb(ci.attrib.get("column", "")), "agg": T_AGG.get(der), "date": T_DATE.get(der),
                "user": der == "User", "q": ci.attrib.get("type") == "quantitative", "der": der}
    return out


def _uses(text, inst, special):
    """Field uses named in a shelf or encoding text, in order."""
    out = []
    for m in _REF.finditer(text or ""):
        dsn, nm = _unb("[" + m.group(1) + "]"), re.sub(r"\\(\W)", r"\1", _unb("[" + m.group(2) + "]"))
        if nm in (":Measure Names", "Multiple Values", "Latitude (generated)", "Longitude (generated)"):
            special.add(nm)
            continue
        i = inst.get((dsn, nm))
        if i:
            out.append(dict(i))
        else:
            # an instance written without its definition: [sum:Sales:qk]
            mm = re.fullmatch(r"(\w+):(.*):(\w\w)", nm)
            if mm:
                der = mm.group(1)
                agg = {"sum": "sum", "avg": "avg", "cnt": "count", "ctd": "countd", "min": "min", "max": "max", "med": "median", "attr": "attr"}.get(der)
                date = {"yr": "year", "qr": "quarter", "mn": "month", "dy": "day", "wk": "week", "tyr": "tyear", "tqr": "tquarter", "tmn": "tmonth", "twk": "tweek", "tdy": "tday"}.get(der)
                out.append({"ds": dsn, "field": mm.group(2), "agg": agg, "date": date, "user": der == "usr", "q": mm.group(3)[0] == "q", "der": der})
    return out


def _tableau_sheet(ws, model, dscap):
    name = ws.attrib.get("name", "Sheet")
    sheet = {"name": name, "kind": "unknown", "raw": "", "shelves": {}, "filters": [], "notes": [], "title": ""}
    view = ws.find("./table/view")
    if view is None:
        return sheet
    title = ws.find("./layout-options/title/formatted-text")
    if title is not None:
        sheet["title"] = "".join((r.text or "") for r in title.findall("./run")).strip().split("\n")[0]
    inst = _instances(view)
    special = set()
    rows = _uses(ws.findtext("./table/rows"), inst, special)
    cols = _uses(ws.findtext("./table/cols"), inst, special)
    lat = "Latitude (generated)" in special or "Longitude (generated)" in special
    panes = ws.findall("./table/panes/pane")
    marks = [p.find("./mark").attrib.get("class", "Automatic") for p in panes if p.find("./mark") is not None] or ["Automatic"]
    enc = {}
    for p in panes:
        e = p.find("./encodings")
        if e is None:
            continue
        for ch in e:
            enc.setdefault(ch.tag, [])
            for u in _uses(ch.attrib.get("column", ""), inst, special):
                if u not in enc[ch.tag]:
                    enc[ch.tag].append(u)
    used_ds = {d.attrib.get("name") for d in view.findall("./datasources/datasource")} - {"Parameters"}
    if len(used_ds) > 1:
        sheet["notes"].append(F("manual", "visual", "This sheet blends two data sources. Power BI needs both in one model with a relationship: build that, then check the chart.",
                                "Esta planilha combina duas fontes de dados. O Power BI precisa das duas no mesmo modelo com uma relação: monte isso e confira o gráfico."))
    is_m = lambda u: bool(u.get("agg") and u["agg"] != "attr") or (u.get("user") and u.get("q")) or (u.get("q") and not u.get("date") and u.get("der") in ("None",) and False)
    for u in rows + cols + [x for v in enc.values() for x in v]:
        u["m"] = is_m(u)
    rm, rd = [u for u in rows if u["m"]], [u for u in rows if not u["m"]]
    cm, cd = [u for u in cols if u["m"]], [u for u in cols if not u["m"]]
    color = enc.get("color", [])
    color_d, color_m = [u for u in color if not u["m"]], [u for u in color if u["m"]]
    text = enc.get("text", [])
    size = enc.get("size", []) + enc.get("wedge-size", [])
    detail = enc.get("lod", [])
    # Measure Names / Measure Values: the measures are listed in the Measure Names filter
    mv = []
    if ":Measure Names" in special or "Multiple Values" in special:
        for flt in view.findall("./filter"):
            if ":Measure Names" in flt.attrib.get("column", ""):
                for gf in flt.iter("groupfilter"):
                    if gf.attrib.get("function") == "member":
                        mv += _uses(gf.attrib.get("member", "").replace("&quot;", "").strip('"'), inst, set())
        for u in mv:
            u["m"] = True
        if not mv:
            sheet["notes"].append(F("review", "visual", "The sheet uses Measure Values but does not list them: add the measures to the visual.",
                                    "A planilha usa Valores de Medida mas não lista quais: adicione as medidas ao visual."))
    mark = marks[0]
    if len(set(marks)) > 1:
        sheet["notes"].append(F("review", "visual", f"Dual axis with different mark types ({', '.join(sorted(set(marks)))}): rebuilt with the first one. Use a combo chart if both matter.",
                                f"Eixo duplo com tipos de marca diferentes ({', '.join(sorted(set(marks)))}): refeito com o primeiro. Use um gráfico combinado se os dois importam."))
        mark = next((m for m in marks if m != "Automatic"), marks[0])
    S = sheet["shelves"]
    has_date = lambda us: any(u.get("date") or (model["_types"].get((u["ds"], u["field"])) in ("date", "datetime")) for u in us)
    kind = "unknown"
    if mark == "Automatic":
        if lat:
            kind = "map"
        elif rm and cm:
            kind = "scatter"
        elif rm:
            kind = "line" if has_date(cd) else "column"
        elif cm:
            kind = "line" if has_date(rd) else "bar"
        elif mv or any(u["m"] for u in text):
            kind = "matrix" if (rd and cd) else ("table" if (rd or cd) else "card")
        elif size and not rows and not cols:
            kind = "treemap"
        else:
            kind = "table"
    elif mark == "Bar":
        kind = "bar" if (cm and not rm) else "column"
    elif mark in ("Line", "Area"):
        kind = mark.lower()
    elif mark == "Pie":
        kind = "pie"
    elif mark == "Text":
        kind = "matrix" if (rd and cd) else ("table" if (rd or cd) else "card")
    elif mark in ("Circle", "Shape"):
        kind = "map" if lat else ("scatter" if (rm and cm) else ("column" if rm else "bar" if cm else "table"))
        if kind in ("column", "bar"):
            sheet["notes"].append(F("review", "visual", "A dot plot (circles on one axis) has no built-in Power BI visual: rebuilt as a bar chart.",
                                    "Um gráfico de pontos (círculos em um eixo) não tem visual nativo no Power BI: refeito como barras."))
    elif mark == "Square":
        kind = "matrix" if (rd and cd) else ("treemap" if size and not rows and not cols else "table")
        if kind == "matrix":
            sheet["notes"].append(F("review", "visual", "Heat map rebuilt as a matrix: turn on background colour by value to get the colours back.",
                                    "Mapa de calor refeito como matriz: ligue a cor de fundo por valor para recuperar as cores."))
    elif mark == "Multipolygon":
        kind = "filledmap"
    elif mark in ("GanttBar", "Polygon", "Heatmap", "VizExtension"):
        kind = "unknown"
        sheet["notes"].append(F("manual", "visual", f"Mark type {mark} has no built-in Power BI visual. Rebuild it with a custom visual or a different chart.",
                                f"O tipo de marca {mark} não tem visual nativo no Power BI. Refaça com um visual customizado ou outro gráfico."))
    sheet["kind"], sheet["raw"] = kind, mark
    values_extra = mv
    if kind in ("column", "line", "area"):
        S["category"], S["values"], S["series"] = cd + ([] if rm else rd), rm or cm, color_d
        if rd and rm:
            sheet["notes"].append(F("review", "visual", "Dimensions on the measure axis make small multiples in Tableau: they were added to the legend or left out. Check the layout.",
                                    "Dimensões no eixo da medida criam pequenos múltiplos no Tableau: foram para a legenda ou ficaram de fora. Confira o layout."))
            if not S["series"]:
                S["series"] = rd[:1]
    elif kind == "bar":
        S["category"], S["values"], S["series"] = rd, cm, color_d
        if cd:
            sheet["notes"].append(F("review", "visual", "Dimensions on the measure axis make small multiples in Tableau: they were added to the legend or left out. Check the layout.",
                                    "Dimensões no eixo da medida criam pequenos múltiplos no Tableau: foram para a legenda ou ficaram de fora. Confira o layout."))
            if not S["series"]:
                S["series"] = cd[:1]
    elif kind == "pie":
        S["category"], S["values"] = color_d or rd or cd, [u for u in size if u["m"]] or rm or cm or [u for u in text if u["m"]]
    elif kind == "scatter":
        S["x"], S["y"], S["detail"], S["series"], S["size"] = cm[:1], rm[:1], [u for u in detail + rd + cd if not u["m"]], color_d, [u for u in size if u["m"]]
        if len(cm) > 1 or len(rm) > 1:
            sheet["notes"].append(F("review", "visual", "Several measures on one axis: only the first pair was placed in the scatter chart.",
                                    "Várias medidas no mesmo eixo: só o primeiro par foi colocado no gráfico de dispersão."))
    elif kind in ("table", "card"):
        S["category"] = rd + cd
        S["values"] = values_extra or [u for u in text if u["m"]] or rm or cm
    elif kind == "matrix":
        S["rows"], S["cols"] = rd, cd
        S["values"] = values_extra or [u for u in text if u["m"]] or color_m or rm or cm
    elif kind in ("map", "filledmap"):
        geo = [u for u in detail + color_d + rd + cd if not u["m"]]
        S["category"], S["size"], S["series"] = geo[:1], [u for u in size if u["m"]] or color_m[:1], [u for u in color_d if u not in geo[:1]][:1]
    elif kind == "treemap":
        S["category"], S["values"] = [u for u in text + detail + color_d if not u["m"]][:2], [u for u in size if u["m"]]
    else:
        S["category"], S["values"] = rd + cd, rm + cm
    if values_extra and kind in ("column", "bar", "line", "area"):
        S["values"] = values_extra
    if color_m and kind not in ("matrix", "map", "filledmap"):
        sheet["notes"].append(F("review", "visual", "Colour by a measure was not carried: set conditional formatting on the data colours.",
                                "A cor por medida não foi levada: configure formatação condicional nas cores dos dados."))
    S["tooltip"] = [u for u in enc.get("tooltip", []) if u["m"]]
    for role in list(S):
        seen_u, uniq = set(), []
        for u in S[role]:
            key = (u.get("ds"), u["field"], u.get("agg"), u.get("date"))
            if key not in seen_u:
                seen_u.add(key)
                uniq.append(u)
        S[role] = uniq
    # filters
    for flt in view.findall("./filter"):
        colref = flt.attrib.get("column", "")
        if ":Measure Names" in colref:
            continue
        if "Action (" in colref or "Tooltip (" in colref:
            sheet["actions"] = True
            continue
        us = _uses(colref, inst, set())
        m = _REF.fullmatch(colref.strip())
        if not us and m:
            us = [{"ds": _unb("[" + m.group(1) + "]"), "field": _unb("[" + m.group(2) + "]"), "agg": None, "date": None}]
        if not us:
            continue
        f = {"use": us[0], "cls": flt.attrib.get("class", "categorical"), "values": None, "exclude": False}
        if f["cls"] == "categorical":
            members = [g.attrib.get("member", "") for g in flt.iter("groupfilter") if g.attrib.get("function") == "member"]
            fns = {g.attrib.get("function") for g in flt.iter("groupfilter")}
            if members and fns <= {"member", "union", "except", "level-members"}:
                f["values"] = [_tableau_literal(x) for x in members]
                f["exclude"] = "except" in fns
            elif fns - {"level-members", "member", "union"}:
                sheet["notes"].append(F("review", "visual", f"The filter on [{us[0]['field']}] uses a condition or top N: it was added without its rule.",
                                        f"O filtro em [{us[0]['field']}] usa condição ou top N: foi adicionado sem a regra."))
        elif f["cls"] == "quantitative":
            f["min"], f["max"] = flt.findtext("./min"), flt.findtext("./max")
        else:
            sheet["notes"].append(F("review", "visual", f"The {f['cls']} filter on [{us[0]['field']}] was added without its rule: set it again.",
                                    f"O filtro {f['cls']} em [{us[0]['field']}] foi adicionado sem a regra: configure de novo."))
        sheet["filters"].append(f)
    # table calculations placed on the sheet
    for u in rows + cols + [x for v in enc.values() for x in v]:
        if u.get("der", "").startswith(("Rank", "Running", "Window", "Total", "PctTotal", "Diff", "PctDiff", "Index")):
            sheet["notes"].append(F("manual", "visual", f"Quick table calculation ({u['der']}) on [{u['field']}]: rebuild it as a visual calculation or a measure.",
                                    f"Cálculo de tabela rápido ({u['der']}) em [{u['field']}]: refaça como cálculo visual ou medida."))
    if ws.find("./table/view/sort") is not None or ws.find("./table/view/shelf-sorts") is not None or view.find("./computed-sort") is not None:
        sheet["sorted"] = True
    if view.find(".//reference-line") is not None or ws.find(".//reference-line") is not None:
        sheet["notes"].append(F("review", "visual", "Reference lines, bands and trend lines are not carried: add them in the analytics pane.",
                                "Linhas de referência, faixas e linhas de tendência não são levadas: adicione no painel de análise."))
    return sheet


def _tableau_literal(x):
    x = (x or "").replace("&quot;", '"')
    if x in ("%null%",):
        return None
    if len(x) >= 2 and x[0] == '"' and x[-1] == '"':
        return x[1:-1]
    if re.fullmatch(r"#\d{4}-\d\d-\d\d[^#]*#", x):
        return {"date": x.strip("#")[:10]}
    try:
        return int(x)
    except ValueError:
        try:
            return float(x)
        except ValueError:
            return x


def _zones(zone, out):
    kids = zone.findall("./zone")
    typ = zone.attrib.get("type-v2") or zone.attrib.get("type") or ""
    name = zone.attrib.get("name")
    if not kids or typ in ("filter", "paramctrl", "color", "size", "shape", "text", "title", "bitmap", "web"):
        try:
            box = [int(zone.attrib.get(k, "0")) / 100000.0 for k in ("x", "y", "w", "h")]
        except ValueError:
            box = [0, 0, 1, 1]
        if name and typ in ("", "viz"):
            out.append({"kind": "sheet", "ref": name, "box": box})
        elif typ == "filter":
            out.append({"kind": "filter", "ref": name, "param": zone.attrib.get("param", ""), "box": box})
        elif typ == "paramctrl":
            out.append({"kind": "param", "ref": zone.attrib.get("param", ""), "box": box})
        elif typ == "text":
            txt = "".join((r.text or "") for r in zone.iter("run")).strip()
            out.append({"kind": "text", "ref": txt, "box": box})
        elif typ == "title":
            out.append({"kind": "title", "ref": "", "box": box})
        elif typ in ("bitmap", "web"):
            out.append({"kind": "image" if typ == "bitmap" else "web", "ref": zone.attrib.get("param", ""), "box": box})
        elif typ in ("color", "size", "shape"):
            out.append({"kind": "legend", "ref": name or "", "box": box})
    for k in kids:
        _zones(k, out)


def read_tableau(xml_text, name="workbook"):
    try:
        root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    except ET.ParseError as e:
        raise ValueError(f"not a readable Tableau workbook: {e}")
    if root.tag == "datasource":
        # a .tds: one data source, no sheets
        wrap = ET.Element("workbook")
        dss = ET.SubElement(wrap, "datasources")
        dss.append(root)
        root = wrap
    if root.tag != "workbook":
        raise ValueError("not a Tableau workbook (.twb) or data source (.tds)")
    model = {"name": name, "source": "tableau", "version": root.attrib.get("version", ""), "tables": [], "rels": [], "calcs": [],
             "params": [], "sheets": [], "pages": [], "findings": [], "_types": {}}
    fieldmap = {}
    dscap = {}
    for ds in root.findall("./datasources/datasource"):
        dsn = ds.attrib.get("name", "")
        dscap[dsn] = ds.attrib.get("caption") or dsn
        if dsn == "Parameters":
            _tableau_params(ds, model, fieldmap)
        else:
            _tableau_datasource(ds, model, fieldmap, dsn)
    model["_fieldmap"] = fieldmap
    model["_types"] = {k: v.get("type") for k, v in fieldmap.items()}
    # two data sources may hold tables with the same name: make the names unique
    seen = {}
    for t in model["tables"]:
        base, k = t["name"], 2
        while t["name"].lower() in seen:
            t["name"] = f"{base} {k}"
            k += 1
        seen[t["name"].lower()] = 1
        if t["name"] != base:
            for key, v in fieldmap.items():
                if v.get("table") == base and dscap.get(key[0]) == t.get("ds"):
                    v["table"] = t["name"]
            for r in model["rels"]:
                pass
    # ad-hoc calculations typed straight on a shelf live only in their worksheet
    for ws in root.findall("./worksheets/worksheet"):
        for dep in ws.findall("./table/view/datasource-dependencies"):
            dsn = dep.attrib.get("datasource", "")
            for col in dep.findall("./column"):
                calc = col.find("./calculation")
                internal = _unb(col.attrib.get("name", ""))
                if calc is None or calc.attrib.get("class") != "tableau" or (dsn, internal) in fieldmap or dsn not in model.get("_ds_first", {}):
                    continue
                formula = calc.attrib.get("formula", "")
                caption = col.attrib.get("caption") or (formula if len(formula) <= 40 else formula[:37] + "...")
                main = model["_ds_first"][dsn]
                fieldmap[(dsn, internal)] = {"table": main, "out": caption, "kind": "calc", "type": T_TYPES.get(col.attrib.get("datatype"), "real"), "role": col.attrib.get("role", "")}
                model["calcs"].append({"id": internal, "ds": dsn, "name": caption, "formula": formula, "table": main, "measure": None, "role": col.attrib.get("role", ""),
                                       "tformat": "", "hidden": False, "type": T_TYPES.get(col.attrib.get("datatype"), "real")})
    model["_types"] = {k: v.get("type") for k, v in fieldmap.items()}
    for ws in root.findall("./worksheets/worksheet"):
        model["sheets"].append(_tableau_sheet(ws, model, dscap))
    for db in root.findall("./dashboards/dashboard"):
        size = db.find("./size")
        w = int((size.attrib.get("maxwidth") or size.attrib.get("minwidth") or 1200)) if size is not None else 1200
        h = int((size.attrib.get("maxheight") or size.attrib.get("minheight") or 800)) if size is not None else 800
        items = []
        z = db.find("./zones")
        if z is not None:
            for zone in z.findall("./zone"):
                _zones(zone, items)
        title = db.find("./layout-options/title/formatted-text")
        page = {"name": db.attrib.get("name", "Dashboard"), "w": w, "h": h, "items": items,
                "title": "".join((r.text or "") for r in title.findall("./run")).strip() if title is not None else ""}
        if db.find("./devicelayouts") is not None:
            page["devices"] = True
        model["pages"].append(page)
    acts = root.findall("./actions/action") + root.findall(".//dashboard/actions/action")
    kinds = {}
    for a in acts:
        cmd = a.find("./command")
        k = (cmd.attrib.get("command", "") if cmd is not None else "") or "action"
        kinds[k] = kinds.get(k, 0) + 1
    if acts:
        model["findings"].append(F("review", "interaction", f"{len(acts)} dashboard action(s) (filter, highlight, URL). Power BI cross-filters visuals on click by default; URL and navigation actions need buttons or drill-through.",
                                   f"{len(acts)} ação(ões) de dashboard (filtro, destaque, URL). O Power BI já filtra os visuais ao clicar; ações de URL e navegação precisam de botões ou drill-through."))
    stories = root.findall("./stories/story") or root.findall(".//story")
    if stories:
        model["findings"].append(F("manual", "interaction", f"{len(stories)} story(ies): Power BI has no stories. Use bookmarks with a page navigator.",
                                   f"{len(stories)} história(s): o Power BI não tem histórias. Use indicadores com um navegador de páginas."))
    if model.get("extracts"):
        model["findings"].append(F("review", "source", "The workbook reads from an extract (.hyper). The model points at the original connection; set up scheduled refresh in Power BI.",
                                   "A pasta de trabalho lê de uma extração (.hyper). O modelo aponta para a conexão original; configure a atualização agendada no Power BI."))
    return model


# ====================================================================== Power BI
P_TYPES = {"string": "string", "int64": "integer", "double": "real", "decimal": "real", "datetime": "datetime", "boolean": "boolean",
           "date": "date", "binary": "string", "variant": "string", "currency": "real"}
P_GEO = {"Country": "Country", "StateOrProvince": "StateOrProvince", "City": "City", "PostalCode": "PostalCode", "County": "County",
         "Latitude": "Latitude", "Longitude": "Longitude", "Place": "City", "Address": "City", "Continent": "Country"}


def _tmdl_name(s):
    """A TMDL object name: 'quoted name' or bare; returns (name, rest of the line)."""
    s = s.lstrip()
    if s.startswith("'"):
        i, out = 1, []
        while i < len(s):
            if s[i] == "'":
                if s.startswith("''", i):
                    out.append("'")
                    i += 2
                    continue
                return "".join(out), s[i + 1:]
            out.append(s[i])
            i += 1
        return "".join(out), ""
    m = re.match(r"[^\s=:.]+", s)
    return (m.group(0), s[m.end():]) if m else ("", s)


def _tmdl_ref(s):
    """Table.Column or 'Ta ble'.'Col umn' -> (table, column)."""
    t, rest = _tmdl_name(s)
    rest = rest.lstrip()
    if rest.startswith("."):
        c, _ = _tmdl_name(rest[1:])
        return t, c
    return t, ""


def _indent(line):
    n = 0
    for ch in line:
        if ch == "\t":
            n += 1
        elif ch == " ":
            n += 0.25
        else:
            break
    return int(n)


def parse_tmdl(text):
    """A TMDL file -> list of objects {type, name, expr, props: {}, children: [], indent}. Tolerant: unknown lines are kept as props."""
    lines = text.replace("\r\n", "\n").split("\n")
    root = {"type": "root", "name": "", "props": {}, "children": [], "indent": -1}
    stack = [root]
    i = 0
    OBJ = ("table", "column", "measure", "partition", "relationship", "hierarchy", "level", "role", "tablePermission", "expression",
           "calculationGroup", "calculationItem", "model", "database", "annotation", "variation", "culture", "cultureInfo", "perspective",
           "dataSource", "queryGroup", "function", "calendar", "columnPermission", "member", "linguisticMetadata", "translation")
    desc = []
    while i < len(lines):
        raw = lines[i]
        if not raw.strip():
            i += 1
            continue
        ind = _indent(raw)
        s = raw.strip()
        if s.startswith("///"):
            desc.append(s[3:].strip())
            i += 1
            continue
        while len(stack) > 1 and ind <= stack[-1]["indent"]:
            stack.pop()
        parent = stack[-1]
        word = re.match(r"[A-Za-z]+", s)
        kw = word.group(0) if word else ""
        rest = s[len(kw):]

        def take_expr(first, base_indent):
            """An expression after '=': on the same line, or the deeper-indented lines that follow (``` blocks too)."""
            nonlocal i
            first = first.strip()
            if first.startswith("```"):
                buf = [first[3:]] if first[3:].strip() else []
                i += 1
                while i < len(lines) and "```" not in lines[i]:
                    buf.append(lines[i])
                    i += 1
                i += 1
                return _dedent(buf)
            if first:
                i += 1
                return first
            buf = []
            i += 1
            while i < len(lines):
                ln = lines[i]
                if ln.strip() and _indent(ln) <= base_indent:
                    break
                # a property line of the object ends the expression: it sits exactly one level deeper
                if ln.strip() and _indent(ln) == base_indent + 1 and re.match(r"\s*(formatString|lineageTag|displayFolder|dataType|summarizeBy|isHidden|description|mode|dataCategory|sortByColumn|annotation|changedProperty|extendedProperty|formatStringDefinition|detailRowsDefinition|isDataTypeInferred|sourceLineageTag|queryGroup|ordinal|dataView|kpi|isNameInferred|isAvailableInMdx|encodingHint|sourceProviderType)\b", ln):
                    break
                buf.append(ln)
                i += 1
            while buf and not buf[-1].strip():
                buf.pop()
            return _dedent(buf)

        if kw in OBJ and (rest[:1] in (" ", "") ) and not (kw in ("culture",) and ":" in s and "=" not in s) and not (":" in s.split("=")[0] and kw not in ("partition",) and not rest.strip().startswith("'") and re.match(r"\s*:", rest)):
            name, tail = _tmdl_name(rest)
            obj = {"type": kw, "name": name, "props": {}, "children": [], "indent": ind, "expr": None, "desc": " ".join(desc)}
            desc = []
            tail = tail.strip()
            if tail.startswith("="):
                if kw == "partition":
                    obj["ptype"] = tail[1:].strip()
                    i += 1
                elif kw == "annotation":
                    obj["expr"] = tail[1:].strip()
                    i += 1
                else:
                    obj["expr"] = take_expr(tail[1:], ind)
            else:
                i += 1
            parent["children"].append(obj)
            stack.append(obj)
            continue
        desc = []
        # property: "name: value", "name = expression", or a bare flag
        m = re.match(r"([A-Za-z_]\w*)\s*(:|=)?\s*(.*)", s)
        if m and m.group(2) == "=":
            key = m.group(1)
            parent["props"][key] = take_expr(m.group(3), ind)
            continue
        if m and m.group(2) == ":":
            parent["props"][m.group(1)] = m.group(3).strip()
        elif m:
            parent["props"][m.group(1)] = True
        i += 1
    return root["children"]


def _dedent(buf):
    lines = [b.replace("\t", "    ") for b in buf]
    n = min((len(b) - len(b.lstrip()) for b in lines if b.strip()), default=0)
    return "\n".join(b[n:] if b.strip() else "" for b in lines).strip("\n")


M_SOURCES = [
    (r"Sql\.Databases?\s*\(", "sqlserver"), (r"PostgreSQL\.Database\s*\(", "postgres"), (r"Snowflake\.Databases\s*\(", "snowflake"),
    (r"GoogleBigQuery\.Database\s*\(", "bigquery"), (r"AmazonRedshift\.Database\s*\(", "redshift"), (r"MySQL\.Database\s*\(", "mysql"),
    (r"Oracle\.Database\s*\(", "oracle"), (r"Databricks\.(Catalogs|Query)\s*\(", "databricks"), (r"DatabricksMultiCloud\.Catalogs\s*\(", "databricks"),
    (r"Teradata\.Database\s*\(", "teradata"), (r"AmazonAthena\.Databases\s*\(", "athena"), (r"Trino\.\w+\s*\(", "trino"),
    (r"Excel\.Workbook\s*\(", "excel-direct"), (r"Csv\.Document\s*\(", "textscan"), (r"OData\.Feed\s*\(", "odata"),
    (r"SharePoint\.\w+\s*\(", "sharepoint"), (r"Odbc\.(DataSource|Query)\s*\(", "odbc"), (r"AnalysisServices\.Databases?\s*\(", "ssas"),
    (r"PowerPlatform\.Dataflows\s*\(", "dataflow"), (r"Lakehouse\.Contents\s*\(", "fabric"), (r"Fabric\.Warehouse\s*\(", "fabric"),
    (r"Web\.Contents\s*\(", "web"), (r"Json\.Document\s*\(", "json"), (r"Table\.FromRows\s*\(", "inline"), (r"#table\s*\(", "inline"),
]
# Power Query steps that only pick, rename or type columns: they carry no logic a person must rebuild
M_PLAIN = ("Table.TransformColumnTypes", "Table.PromoteHeaders", "Table.RenameColumns", "Table.SelectColumns", "Table.RemoveColumns",
           "Table.ReorderColumns", "Table.Buffer")


def _m_strings(call_args):
    return re.findall(r'"((?:[^"]|"")*)"', call_args)


_M_CARRIED = re.compile(r'Csv\.Document\s*\(\s*Binary\.Decompress\s*\(\s*Binary\.FromText\s*\(\s*"([A-Za-z0-9+/=\s]*)"\s*,\s*BinaryEncoding\.Base64\s*\)\s*,\s*Compression\.Deflate')


def _m_carried(text):
    """A text file carried inside a query -> {"data"}: its text, with the headers the query's rename step gives."""
    m = _M_CARRIED.search(text)
    if not m:
        return {}
    try:
        d = zlib.decompressobj(-15)
        raw = d.decompress(base64.b64decode(m.group(1)), 32 * 1024 * 1024)
        if d.unconsumed_tail:
            return {}
        data = raw.decode("utf-8-sig")
    except (ValueError, zlib.error):
        return {}
    ren = re.search(r"Table\.RenameColumns\s*\([^{]*\{(.*?)\}\s*(?:,\s*MissingField\.\w+\s*)?\)", text, re.S)
    if ren:
        head, nl, rest = data.partition("\n")
        for old, new in re.findall(r'\{\s*"((?:[^"]|"")*)"\s*,\s*"((?:[^"]|"")*)"\s*\}', ren.group(1)):
            old, new = old.replace('""', '"'), new.replace('""', '"')
            head = re.sub(r'(^|[,;\t|])("?)' + re.escape(old) + r'\2(?=[,;\t|\r]|$)', lambda k: k.group(1) + '"' + new.replace('"', '""') + '"', head, count=1)
        data = head + nl + rest
    return {"data": data}


def read_m(m_text, shared):
    """A partition's Power Query: where it reads from, and how many steps carry real logic."""
    src = {"kind": "unknown", "cls": "", "m": m_text}
    text = m_text
    cls = None
    for pat, c in M_SOURCES:
        mm = re.search(pat, text)
        if mm:
            cls = c
            args = text[mm.end(): mm.end() + 600]
            strs = _m_strings(args.split(")")[0] if ")" in args else args)
            break
    if cls is None:
        # the source may be another query (a shared expression or a referenced table)
        ref = re.search(r"Source\s*=\s*(#\"[^\"]+\"|[A-Za-z_]\w*)\s*[,\n]", text)
        if ref:
            nm = ref.group(1).strip('#"')
            if nm in shared:
                inner = read_m(shared[nm], {})
                inner["m"] = m_text
                inner["via"] = nm
                return inner
        return src
    src["cls"] = cls
    val = lambda s: shared.get("__param__" + s, s)
    if cls in ("sqlserver", "postgres", "mysql", "redshift", "teradata", "oracle", "ssas"):
        idents = re.findall(r"\(\s*([^,)]+)\s*(?:,\s*([^,)\[]+))?", args[:300] if False else text[mm.end() - 1: mm.end() + 300])
        a = idents[0] if idents else ("", "")
        g = lambda s: (val(s.strip().strip('"')) if s else "")
        src["server"], src["db"] = g(a[0]), g(a[1])
    elif cls == "snowflake":
        src["server"] = strs[0] if strs else ""
        src["warehouse"] = strs[1] if len(strs) > 1 else ""
    elif cls == "databricks":
        src["server"] = strs[0] if strs else ""
        src["http_path"] = strs[1] if len(strs) > 1 else ""
    elif cls in ("excel-direct", "textscan", "json"):
        f = re.search(r'File\.Contents\s*\(\s*"((?:[^"]|"")*)"', text) or re.search(r'Web\.Contents\s*\(\s*"((?:[^"]|"")*)"', text)
        src["file"] = f.group(1) if f else ""
        src.update(_m_carried(text))
    # navigation: {[Schema="dbo",Item="Orders"]}[Data] or {[Name="X",Kind="Table"]}[Data]
    navs = re.findall(r"\{\s*\[([^\]]+)\]\s*\}\s*\[(?:Data|Content)\]", text)
    names = []
    for nav in navs:
        kv = dict(re.findall(r'(\w+)\s*=\s*"((?:[^"]|"")*)"', nav))
        if "Schema" in kv and "Item" in kv:
            src["schema"], src["table"] = kv["Schema"], kv["Item"]
        elif "Item" in kv:
            src["table"] = kv["Item"]
        elif "Name" in kv:
            names.append((kv["Name"], kv.get("Kind", "")))
    if names and "table" not in src:
        kinds = {k: n for n, k in names if k}
        if "Table" in kinds or "View" in kinds:
            src["table"] = kinds.get("Table") or kinds.get("View")
            if "Schema" in kinds:
                src["schema"] = kinds["Schema"]
            if "Database" in kinds:
                src["db"] = kinds["Database"]
        else:
            seq = [n for n, _k in names]
            src["table"] = seq[-1]
            if len(seq) >= 2:
                src["schema"] = seq[-2]
            if len(seq) >= 3:
                src["db"] = seq[-3]
    q = re.search(r'Value\.NativeQuery\s*\([^,]+,\s*"((?:[^"]|"")*)"', text, re.S) or re.search(r'\[\s*Query\s*=\s*"((?:[^"]|"")*)"', text, re.S)
    if q:
        src["kind"] = "sql"
        src["sql"] = q.group(1).replace('""', '"').replace("#(lf)", "\n").replace("#(tab)", "\t").replace("#(cr)", "")
    elif src.get("table"):
        src["kind"] = "table"
    elif cls in ("excel-direct", "textscan", "json", "web", "odata", "sharepoint"):
        src["kind"] = "file"
    elif cls == "inline":
        src["kind"] = "inline"
    # steps with logic
    steps = re.findall(r"=\s*((?:Table|List|Record|Text|Number|Date|DateTime|Splitter|Combiner)\.\w+)\s*\(", text)
    logic = [s for s in steps if s not in M_PLAIN and not any(re.match(p.replace("\\s*\\(", ""), s) for p, _c in M_SOURCES)]
    src["steps"] = logic
    return src


def _field_expr(f):
    """A PBIR field expression -> field use."""
    if not isinstance(f, dict):
        return None
    if "Column" in f:
        c = f["Column"]
        return {"table": c.get("Expression", {}).get("SourceRef", {}).get("Entity", ""), "field": c.get("Property", ""), "agg": None, "date": None, "m": False}
    if "Measure" in f:
        c = f["Measure"]
        return {"table": c.get("Expression", {}).get("SourceRef", {}).get("Entity", ""), "field": c.get("Property", ""), "agg": None, "date": None, "m": True, "measure": True}
    if "Aggregation" in f:
        a = f["Aggregation"]
        u = _field_expr(a.get("Expression", {}))
        if u:
            u["agg"] = {0: "sum", 1: "avg", 2: "countd", 3: "min", 4: "max", 5: "count", 6: "median", 7: "stdev", 8: "var"}.get(a.get("Function"), "sum")
            u["m"] = True
        return u
    if "HierarchyLevel" in f:
        h = f["HierarchyLevel"]
        level = h.get("Level", "")
        hx = h.get("Expression", {}).get("Hierarchy", {})
        pv = hx.get("Expression", {}).get("PropertyVariationSource")
        if pv:
            return {"table": pv.get("Expression", {}).get("SourceRef", {}).get("Entity", ""), "field": pv.get("Property", ""), "agg": None,
                    "date": {"Year": "year", "Quarter": "quarter", "Month": "month", "Day": "day"}.get(level), "m": False}
        return {"table": hx.get("Expression", {}).get("SourceRef", {}).get("Entity", ""), "field": level, "agg": None, "date": None, "m": False, "hier": hx.get("Hierarchy", "")}
    return None


P_VISUALS = {
    "clusteredBarChart": "bar", "barChart": "stackedbar", "hundredPercentStackedBarChart": "stackedbar",
    "clusteredColumnChart": "column", "columnChart": "stackedcolumn", "hundredPercentStackedColumnChart": "stackedcolumn",
    "lineChart": "line", "areaChart": "area", "stackedAreaChart": "area", "hundredPercentStackedAreaChart": "area",
    "pieChart": "pie", "donutChart": "pie", "scatterChart": "scatter", "tableEx": "table", "pivotTable": "matrix",
    "card": "card", "cardVisual": "card", "multiRowCard": "card", "map": "map", "azureMap": "map", "filledMap": "filledmap",
    "shapeMap": "filledmap", "slicer": "slicer", "advancedSlicerVisual": "slicer", "listSlicer": "slicer", "textSlicer": "slicer",
    "treemap": "treemap", "textbox": "text", "image": "image", "shape": "decor", "basicShape": "decor", "actionButton": "button",
    "lineClusteredColumnComboChart": "combo", "lineStackedColumnComboChart": "combo", "funnel": "funnel", "waterfallChart": "waterfall",
    "gauge": "gauge", "kpi": "kpi", "ribbonChart": "stackedcolumn", "bookmarkNavigator": "button", "pageNavigator": "button",
}
P_MANUAL = {"decompositionTreeVisual": "Decomposition tree", "keyDriversVisual": "Key influencers", "qnaVisual": "Q&A", "scriptVisual": "R visual",
            "pythonVisual": "Python visual", "aiNarratives": "Smart narrative", "rdlVisual": "Paginated report", "esriVisual": "ArcGIS map"}


def _pbir_visual(v, where):
    vis = v.get("visual") or {}
    vt = vis.get("visualType", "")
    pos = v.get("position", {})
    sheet = {"name": v.get("name", ""), "kind": P_VISUALS.get(vt, "unknown"), "raw": vt, "shelves": {}, "filters": [], "notes": [], "title": "",
             "pos": [pos.get("x", 0), pos.get("y", 0), pos.get("width", 300), pos.get("height", 200)], "z": pos.get("z", 0)}
    if v.get("visualGroup"):
        sheet["kind"] = "group"
        return sheet
    qs = (vis.get("query") or {}).get("queryState") or {}
    roles = {}
    for role, q in qs.items():
        us = []
        for p in q.get("projections", []):
            u = _field_expr(p.get("field"))
            if u:
                if p.get("displayName"):
                    u["label"] = p["displayName"]
                us.append(u)
        roles[role] = us
    S = sheet["shelves"]
    k = sheet["kind"]
    g = lambda *names: [u for n in names for u in roles.get(n, [])]
    if k in ("bar", "stackedbar", "column", "stackedcolumn", "line", "area", "funnel", "waterfall", "combo"):
        S["category"], S["values"], S["series"] = g("Category"), g("Y", "Y2"), g("Series", "Breakdown")
        if k == "combo":
            sheet["notes"].append(F("review", "visual", "Combo chart rebuilt as a dual-axis sheet: check which measures are bars and which are lines.",
                                    "Gráfico combinado refeito como planilha de eixo duplo: confira quais medidas são barras e quais são linhas."))
        if k in ("funnel", "waterfall"):
            sheet["notes"].append(F("review", "visual", f"{vt} rebuilt as a bar chart: Tableau has no built-in {k} chart.",
                                    f"{vt} refeito como gráfico de barras: o Tableau não tem gráfico de {k} nativo."))
        if "hundredPercent" in vt:
            sheet["notes"].append(F("review", "visual", "100% stacked: add a percent-of-total table calculation to the measure in Tableau.",
                                    "100% empilhado: adicione um cálculo de tabela de percentual do total à medida no Tableau."))
    elif k == "pie":
        S["category"], S["values"] = g("Category", "Series"), g("Y")
    elif k == "scatter":
        S["x"], S["y"], S["size"], S["detail"], S["series"] = g("X"), g("Y"), g("Size"), g("Category", "Details"), g("Series")
        # a text column on X makes it a categorical scatter
        if S["x"] and not S["x"][0]["m"]:
            S["category"], S["x"] = S["x"], []
    elif k == "table":
        vals = g("Values")
        S["category"], S["values"] = [u for u in vals if not u["m"]], [u for u in vals if u["m"]]
    elif k == "matrix":
        S["rows"], S["cols"], S["values"] = g("Rows"), g("Columns"), g("Values")
    elif k == "card":
        vals = g("Values", "Data", "Fields")
        S["values"], S["category"] = [u for u in vals if u["m"]], [u for u in vals if not u["m"]]
    elif k in ("map", "filledmap"):
        S["category"], S["size"], S["series"] = g("Category", "Location"), g("Size", "Y", "Color", "Gradient"), g("Series", "Legend")
        if g("X", "Longitude") or g("Y", "Latitude"):
            S["lon"], S["lat"] = g("X", "Longitude"), g("Latitude")
    elif k == "slicer":
        S["category"] = g("Values")
    elif k == "treemap":
        S["category"], S["values"] = g("Group", "Details"), g("Values")
    elif k in ("gauge", "kpi"):
        S["values"] = g("Y", "Indicator", "TargetValue", "Goal")
        S["category"] = g("TrendLine")
        sheet["notes"].append(F("review", "visual", f"{vt} rebuilt as a big number: Tableau has no built-in {k} visual.",
                                f"{vt} refeito como um número grande: o Tableau não tem visual de {k} nativo."))
        sheet["kind"] = "card"
    elif k == "text":
        try:
            paras = vis["objects"]["general"][0]["properties"]["paragraphs"]
            sheet["text"] = "\n".join("".join(r.get("value", "") for r in p.get("textRuns", [])) for p in paras)
        except (KeyError, IndexError, TypeError):
            sheet["text"] = ""
    elif k == "unknown":
        label = P_MANUAL.get(vt)
        S["category"] = [u for us in roles.values() for u in us if not u["m"]]
        S["values"] = [u for us in roles.values() for u in us if u["m"]]
        if label:
            sheet["notes"].append(F("manual", "visual", f"{label} has no Tableau equivalent. Its fields are listed so a person can design a replacement.",
                                    f"{label} não tem equivalente no Tableau. Os campos estão listados para uma pessoa desenhar um substituto."))
        else:
            sheet["notes"].append(F("manual", "visual", f"'{vt}' is a custom visual. Custom visuals do not run in Tableau: redraw it with native marks or a viz extension.",
                                    f"'{vt}' é um visual customizado. Visuais customizados não rodam no Tableau: redesenhe com marcas nativas ou uma extensão."))
    try:
        t = vis["visualContainerObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"]
        sheet["title"] = t.strip("'").replace("''", "'")
    except (KeyError, IndexError, TypeError):
        pass
    for flt in (v.get("filterConfig") or {}).get("filters", []):
        f = _pbir_filter(flt)
        if f:
            sheet["filters"].append(f)
    return sheet


def _literal(v):
    v = str(v)
    if v == "null":
        return None
    if v.startswith("'") and v.endswith("'"):
        return v[1:-1].replace("''", "'")
    if v.startswith("datetime'"):
        return {"date": v[9:19]}
    if v in ("true", "false"):
        return v == "true"
    try:
        return int(v[:-1]) if v.endswith("L") else float(v[:-1]) if v[-1:] in "DM" else float(v) if "." in v else int(v)
    except ValueError:
        return v


def _pbir_filter(flt):
    u = _field_expr(flt.get("field"))
    if not u:
        return None
    f = {"use": u, "cls": "categorical", "values": None, "exclude": False}
    where = (flt.get("filter") or {}).get("Where") or []
    if not where:
        return f
    if len(where) == 1:
        cond = where[0].get("Condition", {})
        neg = False
        if "Not" in cond:
            neg, cond = True, cond["Not"].get("Expression", {})
        if "In" in cond and len(cond["In"].get("Expressions", [])) == 1:
            try:
                f["values"] = [_literal(row[0]["Literal"]["Value"]) for row in cond["In"]["Values"]]
                f["exclude"] = neg
                return f
            except (KeyError, IndexError, TypeError):
                pass
    f["complex"] = True
    return f


def read_powerbi(files, name="report"):
    """files: {path: text}. Reads the semantic model (TMDL or model.bim) and the report (PBIR or legacy report.json)."""
    model = {"name": name, "source": "powerbi", "tables": [], "rels": [], "calcs": [], "params": [], "sheets": [], "pages": [], "findings": []}
    paths = sorted(files)
    tmdl = [p for p in paths if p.lower().endswith(".tmdl")]
    bim = [p for p in paths if p.lower().endswith("model.bim")]
    if not tmdl and not bim:
        raise ValueError("no semantic model found: save the report as a Power BI project (.pbip) and drop the whole folder")
    # several models in one folder: take the one the first report points at, else the first
    roots = sorted({p.split("/definition/")[0] for p in tmdl if "/definition/" in p} | {p.rsplit("/", 1)[0] if "/" in p else "" for p in bim})
    report_roots = sorted({p.split("/definition/")[0] for p in paths if "/definition/pages/" in p} | {p.rsplit("/", 1)[0] for p in paths if p.endswith(".Report/report.json")})
    chosen_report = report_roots[0] if report_roots else None
    chosen_model = roots[0] if roots else ""
    if chosen_report:
        pbir = files.get(chosen_report + "/definition.pbir")
        if pbir:
            try:
                rel = json.loads(pbir).get("datasetReference", {}).get("byPath", {}).get("path", "")
                want = (chosen_report.rsplit("/", 1)[0] + "/" if "/" in chosen_report else "") + rel.replace("../", "")
                want = want.strip("/")
                hit = [r for r in roots if r.strip("/").endswith(rel.replace("../", "").strip("/"))]
                if hit:
                    chosen_model = hit[0]
            except (ValueError, AttributeError):
                pass
    if len(roots) > 1 or len(report_roots) > 1:
        model["findings"].append(F("review", "source", f"The folder holds {len(report_roots)} report(s) and {len(roots)} model(s). Converted: {chosen_report or '-'} with {chosen_model}. Drop one report folder at a time for the others.",
                                   f"A pasta tem {len(report_roots)} relatório(s) e {len(roots)} modelo(s). Convertido: {chosen_report or '-'} com {chosen_model}. Solte uma pasta de relatório por vez para os outros."))
    model["name"] = (chosen_report or chosen_model or name).rsplit("/", 1)[-1].replace(".Report", "").replace(".SemanticModel", "").replace(".Dataset", "") or name
    mine = [p for p in tmdl if (p.startswith(chosen_model + "/definition/") or (chosen_model == "" and "/" not in p.replace("tables/", "").replace("roles/", "")))
            and "/cultures/" not in p and "/perspectives/" not in p]
    if not mine and tmdl and not bim:
        mine = [p for p in tmdl if "/cultures/" not in p and "/perspectives/" not in p and "TMDLScripts" not in p]
    if mine:
        _read_tmdl_model({p: files[p] for p in mine}, model)
    else:
        b = next(p for p in bim if p.startswith(chosen_model))
        _read_bim(json.loads(files[b]), model)
    if chosen_report:
        pages = [p for p in paths if p.startswith(chosen_report + "/definition/pages/") and p.endswith("/page.json")]
        if pages:
            _read_pbir(files, chosen_report, model)
        elif chosen_report + "/report.json" in files:
            _read_legacy_report(json.loads(files[chosen_report + "/report.json"]), model)
    else:
        model["findings"].append(F("review", "source", "No report folder was found: only the semantic model was read.",
                                   "Nenhuma pasta de relatório foi encontrada: só o modelo semântico foi lido."))
    return model


def _add_table(model, name, cols, measures, parts, hidden, shared, calc_expr=None):
    if name.startswith(("LocalDateTable_", "DateTableTemplate_")):
        model["_autodate"] = model.get("_autodate", 0) + 1
        return
    t = {"name": name, "columns": [], "src": {"kind": "unknown", "cls": ""}, "hidden": hidden}
    if calc_expr is not None:
        t["src"] = {"kind": "calc", "cls": "dax", "dax": calc_expr}
    elif parts:
        t["src"] = read_m(parts, shared)
    for c in cols:
        if c.get("expr") is not None:
            model["calcs"].append({"id": c["name"], "name": c["name"], "formula": c["expr"], "table": name, "measure": False, "column": True,
                                   "format": c.get("format", ""), "hidden": c.get("hidden", False), "type": c.get("type", "real")})
            continue
        col = {"name": c["name"], "source": c.get("source") or c["name"], "type": c.get("type", "string"), "format": c.get("format", "")}
        if c.get("hidden"):
            col["hidden"] = True
        if c.get("geo"):
            col["geo"] = c["geo"]
        if c.get("summarize"):
            col["summarize"] = c["summarize"]
        t["columns"].append(col)
    for m in measures:
        model["calcs"].append({"id": m["name"], "name": m["name"], "formula": m["expr"], "table": name, "measure": True, "format": m.get("format", ""),
                               "hidden": m.get("hidden", False), "desc": m.get("desc", "")})
    model["tables"].append(t)


def _read_tmdl_model(tfiles, model):
    objs = []
    for p, text in tfiles.items():
        objs += parse_tmdl(text)
    shared = {}
    for o in objs:
        if o["type"] == "expression" and o.get("expr") is not None:
            ex = o["expr"]
            shared[o["name"]] = ex
            mm = re.match(r'\s*"((?:[^"]|"")*)"\s*meta\s*\[', ex)
            if mm and "IsParameterQuery=true" in ex.replace(" ", ""):
                shared["__param__" + o["name"]] = mm.group(1)
                model["params"].append({"id": o["name"], "name": o["name"], "type": "string", "value": mm.group(1), "m": True})
    for o in objs:
        if o["type"] == "table":
            cols, meas, part, calc = [], [], None, None
            is_calcgroup = any(ch["type"] == "calculationGroup" for ch in o["children"])
            for ch in o["children"]:
                p = ch["props"]
                if ch["type"] == "column":
                    cols.append({"name": ch["name"], "expr": ch.get("expr"), "source": p.get("sourceColumn"), "type": P_TYPES.get(str(p.get("dataType", "string")).lower(), "string"),
                                 "format": p.get("formatString", ""), "hidden": bool(p.get("isHidden")), "geo": P_GEO.get(str(p.get("dataCategory", ""))),
                                 "summarize": p.get("summarizeBy", "")})
                elif ch["type"] == "measure":
                    meas.append({"name": ch["name"], "expr": ch.get("expr") or "", "format": p.get("formatString", ""), "hidden": bool(p.get("isHidden")), "desc": ch.get("desc", "")})
                elif ch["type"] == "partition":
                    src = ch["props"].get("source")
                    if ch.get("ptype") == "calculated":
                        calc = src if isinstance(src, str) else ""
                    elif isinstance(src, str):
                        part = src
                    if str(ch["props"].get("mode", "")).lower() == "directquery":
                        model["_dq"] = True
                elif ch["type"] == "hierarchy":
                    model.setdefault("hierarchies", []).append({"name": ch["name"], "table": o["name"], "levels": [lv["props"].get("column", lv["name"]) for lv in ch["children"] if lv["type"] == "level"]})
            if is_calcgroup:
                items = [it["name"] for ch in o["children"] if ch["type"] == "calculationGroup" for it in ch["children"] if it["type"] == "calculationItem"]
                model["findings"].append(F("manual", "calc", f"Calculation group '{o['name']}' ({', '.join(items[:6])}): Tableau has no calculation groups. Create one calculation per item and measure, or a parameter that switches between them.",
                                           f"Grupo de cálculo '{o['name']}' ({', '.join(items[:6])}): o Tableau não tem grupos de cálculo. Crie um cálculo por item e medida, ou um parâmetro que alterna entre eles.", o["name"]))
                continue
            _add_table(model, o["name"], cols, meas, part, bool(o["props"].get("isHidden")), shared, calc)
        elif o["type"] == "relationship":
            p = o["props"]
            ft, fc = _tmdl_ref(str(p.get("fromColumn", "")))
            tt, tc = _tmdl_ref(str(p.get("toColumn", "")))
            if ft.startswith("LocalDateTable_") or tt.startswith("LocalDateTable_"):
                continue
            model["rels"].append({"from": (ft, fc), "to": (tt, tc), "active": str(p.get("isActive", "true")).lower() != "false",
                                  "both": str(p.get("crossFilteringBehavior", "")).lower() == "bothdirections",
                                  "m2m": str(p.get("toCardinality", "one")).lower() == "many" and str(p.get("fromCardinality", "many")).lower() == "many"})
        elif o["type"] == "role":
            perms = [(ch["name"], ch.get("expr") or "") for ch in o["children"] if ch["type"] == "tablePermission"]
            if perms and all(e.strip() for _t, e in perms):
                model.setdefault("roles", []).append({"name": o["name"], "perms": perms})
                continue
            model["findings"].append(F("manual", "security", f"Row-level security role '{o['name']}' ({'; '.join(t + ': ' + e.strip()[:60] for t, e in perms) or 'no table filter'}). In Tableau it becomes a user filter or a data policy on a published data source: rebuild and test the row counts per role.",
                                       f"Papel de segurança por linha '{o['name']}' ({'; '.join(t + ': ' + e.strip()[:60] for t, e in perms) or 'sem filtro de tabela'}). No Tableau vira um filtro de usuário ou uma política de dados em fonte publicada: refaça e teste a contagem de linhas por papel.", o["name"]))
    _model_notes(model)


def _read_bim(bim, model):
    m = bim.get("model", bim)
    shared = {}
    for e in m.get("expressions", []):
        ex = e.get("expression")
        shared[e.get("name")] = "\n".join(ex) if isinstance(ex, list) else (ex or "")
    for t in m.get("tables", []):
        j = lambda x: "\n".join(x) if isinstance(x, list) else (x or "")
        cols = [{"name": c.get("name"), "expr": j(c.get("expression")) if c.get("type") == "calculated" else None, "source": c.get("sourceColumn"),
                 "type": P_TYPES.get(str(c.get("dataType", "string")).lower(), "string"), "format": c.get("formatString", ""), "hidden": c.get("isHidden", False),
                 "geo": P_GEO.get(c.get("dataCategory", "")), "summarize": c.get("summarizeBy", "")} for c in t.get("columns", []) if c.get("type") != "rowNumber"]
        meas = [{"name": x.get("name"), "expr": j(x.get("expression")), "format": x.get("formatString", ""), "hidden": x.get("isHidden", False), "desc": j(x.get("description"))} for x in t.get("measures", [])]
        part, calc = None, None
        for p in t.get("partitions", []):
            s = p.get("source", {})
            if s.get("type") == "calculated":
                calc = j(s.get("expression"))
            elif s.get("type") == "m":
                part = j(s.get("expression"))
            if p.get("mode") == "directQuery":
                model["_dq"] = True
        if t.get("calculationGroup"):
            model["findings"].append(F("manual", "calc", f"Calculation group '{t.get('name')}': Tableau has no calculation groups. Create one calculation per item and measure.",
                                       f"Grupo de cálculo '{t.get('name')}': o Tableau não tem grupos de cálculo. Crie um cálculo por item e medida.", t.get("name", "")))
            continue
        _add_table(model, t.get("name"), cols, meas, part, t.get("isHidden", False), shared, calc)
    for r in m.get("relationships", []):
        if str(r.get("toTable", "")).startswith("LocalDateTable_"):
            continue
        model["rels"].append({"from": (r.get("fromTable"), r.get("fromColumn")), "to": (r.get("toTable"), r.get("toColumn")), "active": r.get("isActive", True),
                              "both": r.get("crossFilteringBehavior") == "bothDirections", "m2m": r.get("toCardinality") == "many"})
    for role in m.get("roles", []):
        perms = [(tp.get("name", ""), tp.get("filterExpression") if isinstance(tp.get("filterExpression"), str) else "\n".join(tp.get("filterExpression") or []))
                 for tp in role.get("tablePermissions", [])]
        if perms and all(e.strip() for _t, e in perms):
            model.setdefault("roles", []).append({"name": role.get("name", ""), "perms": perms})
            continue
        model["findings"].append(F("manual", "security", f"Row-level security role '{role.get('name')}'. In Tableau it becomes a user filter or a data policy: rebuild and test the row counts per role.",
                                   f"Papel de segurança por linha '{role.get('name')}'. No Tableau vira um filtro de usuário ou política de dados: refaça e teste a contagem de linhas por papel.", role.get("name", "")))
    _model_notes(model)


def _model_notes(model):
    names = {t["name"] for t in model["tables"]}
    model["rels"] = [r for r in model["rels"] if r["from"][0] in names and r["to"][0] in names]
    if model.pop("_autodate", 0):
        model["findings"].append(F("review", "model", "Auto date/time tables (the hidden date hierarchy Power BI adds to each date column) are not carried. Tableau has its own date parts on every date field.",
                                   "As tabelas de data automáticas (a hierarquia de datas oculta que o Power BI cria para cada coluna de data) não são levadas. O Tableau já tem as partes de data em todo campo de data."))
    if model.pop("_dq", False):
        model["findings"].append(F("review", "source", "DirectQuery tables: use a live connection in Tableau to keep the same behaviour.",
                                   "Tabelas em DirectQuery: use conexão ao vivo no Tableau para manter o mesmo comportamento."))
    for r in model["rels"]:
        if not r.get("active", True):
            model["findings"].append(F("manual", "model", f"Inactive relationship {r['from'][0]}[{r['from'][1]}] -> {r['to'][0]}[{r['to'][1]}] (used through USERELATIONSHIP). Tableau has no inactive relationships: add the table a second time under another name.",
                                       f"Relação inativa {r['from'][0]}[{r['from'][1]}] -> {r['to'][0]}[{r['to'][1]}] (usada com USERELATIONSHIP). O Tableau não tem relações inativas: adicione a tabela uma segunda vez com outro nome."))
        if r.get("both"):
            model["findings"].append(F("review", "model", f"Relationship {r['from'][0]} -> {r['to'][0]} filters in both directions. Tableau relationships already filter both ways: totals can differ where Power BI relied on one direction elsewhere.",
                                       f"A relação {r['from'][0]} -> {r['to'][0]} filtra nos dois sentidos. As relações do Tableau já filtram nos dois: os totais podem diferir onde o Power BI dependia de um só sentido."))
    for t in model["tables"]:
        s = t["src"]
        if s.get("kind") == "calc":
            model["findings"].append(F("manual", "model", f"'{t['name']}' is a calculated table (DAX). Tableau has no calculated tables: build it in the database, in Tableau Prep or as custom SQL.",
                                       f"'{t['name']}' é uma tabela calculada (DAX). O Tableau não tem tabelas calculadas: monte no banco, no Tableau Prep ou como SQL customizado.", t["name"]))
        elif s.get("steps"):
            n = len(s["steps"])
            kinds = ", ".join(sorted(set(x.split(".")[1] for x in s["steps"]))[:5])
            model["findings"].append(F("review", "source", f"'{t['name']}' has {n} Power Query step(s) with logic ({kinds}). Tableau reads the table as it is in the source: move the steps to SQL or Tableau Prep.",
                                       f"'{t['name']}' tem {n} etapa(s) de Power Query com lógica ({kinds}). O Tableau lê a tabela como está na origem: leve as etapas para SQL ou Tableau Prep.", t["name"]))


def _read_pbir(files, root, model):
    base = root + "/definition/"
    order = []
    if base + "pages/pages.json" in files:
        try:
            order = json.loads(files[base + "pages/pages.json"]).get("pageOrder", [])
        except ValueError:
            order = []
    pdirs = sorted({p[len(base + "pages/"):].split("/")[0] for p in files if p.startswith(base + "pages/") and p.endswith("/page.json")})
    pdirs.sort(key=lambda d: order.index(d) if d in order else 999)
    for d in pdirs:
        try:
            pj = json.loads(files[base + f"pages/{d}/page.json"])
        except ValueError:
            continue
        w, h = pj.get("width", 1280), pj.get("height", 720)
        page = {"name": pj.get("displayName", d), "w": w, "h": h, "items": [], "filters": []}
        if pj.get("visibility") == "HiddenInViewMode":
            page["hidden"] = True
        if pj.get("type") == "Drillthrough":
            model["findings"].append(F("manual", "interaction", f"Page '{page['name']}' is a drill-through page. In Tableau use a filter action that goes to the target dashboard.",
                                       f"A página '{page['name']}' é de drill-through. No Tableau use uma ação de filtro que leva ao dashboard de destino.", page["name"]))
        if pj.get("type") == "Tooltip":
            model["findings"].append(F("review", "interaction", f"Page '{page['name']}' is a tooltip page. In Tableau use viz in tooltip.",
                                       f"A página '{page['name']}' é de dica de ferramenta. No Tableau use viz in tooltip.", page["name"]))
        for flt in (pj.get("filterConfig") or {}).get("filters", []):
            f = _pbir_filter(flt)
            if f:
                page["filters"].append(f)
        vpre = base + f"pages/{d}/visuals/"
        vis = []
        for p in sorted(files):
            if p.startswith(vpre) and p.endswith("/visual.json"):
                try:
                    vis.append(_pbir_visual(json.loads(files[p]), page["name"]))
                except ValueError:
                    continue
        vis.sort(key=lambda s: (s["pos"][1], s["pos"][0]))
        used = set()
        for s in vis:
            # sheet names must be unique in a workbook: page + title or type
            label = s["title"] or (s.get("text", "")[:30] if s["kind"] == "text" else "") or s["raw"]
            nm = f"{page['name']} - {label}"[:60]
            base_nm, k = nm, 2
            while nm.lower() in used or any(x["name"].lower() == nm.lower() for x in model["sheets"]):
                nm = f"{base_nm} {k}"
                k += 1
            used.add(nm.lower())
            s["name"] = nm
            x, y, ww, hh = s.pop("pos")
            box = [max(0, x / w), max(0, y / h), min(1, ww / w), min(1, hh / h)]
            kind = {"text": "text", "image": "image", "decor": "decor", "button": "button", "group": "decor"}.get(s["kind"], "sheet")
            page["items"].append({"kind": kind, "ref": s.get("text", "") if kind == "text" else nm, "box": box})
            if kind == "sheet":
                s["page"] = page["name"]
                s["filters"] = s["filters"] + page["filters"]
                model["sheets"].append(s)
        model["pages"].append(page)
    rj = files.get(base + "report.json")
    if rj:
        try:
            rep = json.loads(rj)
            rf = [f for f in ((rep.get("filterConfig") or {}).get("filters", []))]
            if rf:
                fs = [x for x in (_pbir_filter(f) for f in rf) if x]
                for s in model["sheets"]:
                    s["filters"] = s["filters"] + fs
        except ValueError:
            pass
    bm = [p for p in files if p.startswith(base + "bookmarks/") and p.endswith(".bookmark.json")]
    if bm:
        model["findings"].append(F("manual", "interaction", f"{len(bm)} bookmark(s). Tableau has no bookmarks: use parameter actions with dynamic zone visibility, or separate dashboards.",
                                   f"{len(bm)} indicador(es). O Tableau não tem indicadores: use ações de parâmetro com visibilidade dinâmica de zona, ou dashboards separados."))
    if any(i["kind"] == "button" for p in model["pages"] for i in p["items"]):
        model["findings"].append(F("review", "interaction", "Buttons and navigators are not carried: add navigation buttons to the Tableau dashboards.",
                                   "Botões e navegadores não são levados: adicione botões de navegação nos dashboards do Tableau."))
    if any(i["kind"] == "image" for p in model["pages"] for i in p["items"]):
        model["findings"].append(F("review", "visual", "Images are left as empty spaces: add the image files to the Tableau dashboards.",
                                   "As imagens ficam como espaços vazios: adicione os arquivos de imagem nos dashboards do Tableau."))


def _read_legacy_report(rep, model):
    """PBIR-Legacy (one report.json): pages, positions, visual types and the fields of each visual."""
    for sec in rep.get("sections", []):
        w, h = sec.get("width", 1280), sec.get("height", 720)
        page = {"name": sec.get("displayName", sec.get("name", "Page")), "w": w, "h": h, "items": [], "filters": []}
        for vc in sec.get("visualContainers", []):
            try:
                cfg = json.loads(vc.get("config", "{}"))
            except ValueError:
                continue
            sv = cfg.get("singleVisual") or {}
            vt = sv.get("visualType", "")
            proj = sv.get("projections") or {}
            select = {s.get("Name"): s for s in ((sv.get("prototypeQuery") or {}).get("Select") or [])}
            frm = {f.get("Name"): f.get("Entity") for f in ((sv.get("prototypeQuery") or {}).get("From") or [])}

            def fix(e):
                # legacy expressions name the table through an alias (Source): put the entity back
                if isinstance(e, dict):
                    if "SourceRef" in e and "Source" in e["SourceRef"]:
                        return {"SourceRef": {"Entity": frm.get(e["SourceRef"]["Source"], e["SourceRef"]["Source"])}}
                    return {k: fix(v) for k, v in e.items()}
                return e
            qs = {}
            for role, items in proj.items():
                ps = []
                for it in items:
                    sel = select.get(it.get("queryRef"))
                    if sel:
                        ps.append({"field": fix({k: v for k, v in sel.items() if k in ("Column", "Measure", "Aggregation", "HierarchyLevel")})})
                qs[role] = {"projections": ps}
            v = {"name": cfg.get("name", ""), "position": {"x": vc.get("x", 0), "y": vc.get("y", 0), "width": vc.get("width", 300), "height": vc.get("height", 200)},
                 "visual": {"visualType": vt, "query": {"queryState": qs}, "objects": sv.get("objects", {})}}
            s = _pbir_visual(v, page["name"])
            try:
                s["title"] = sv["vcObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"].strip("'")
            except (KeyError, IndexError, TypeError):
                pass
            label = s["title"] or s["raw"]
            nm, k = f"{page['name']} - {label}"[:60], 2
            base_nm = nm
            while any(x["name"].lower() == nm.lower() for x in model["sheets"]):
                nm = f"{base_nm} {k}"
                k += 1
            s["name"] = nm
            x, y, ww, hh = s.pop("pos")
            kind = {"text": "text", "image": "image", "decor": "decor", "button": "button"}.get(s["kind"], "sheet")
            page["items"].append({"kind": kind, "ref": s.get("text", "") if kind == "text" else nm, "box": [x / w, y / h, ww / w, hh / h]})
            if kind == "sheet":
                s["page"] = page["name"]
                model["sheets"].append(s)
        model["pages"].append(page)
    model["findings"].append(F("review", "source", "The report is in the older single-file format (report.json). Filters set on visuals were not read: save the project in Power BI Desktop (September 2026 or later) to upgrade it, then convert again.",
                               "O relatório está no formato antigo de arquivo único (report.json). Os filtros dos visuais não foram lidos: salve o projeto no Power BI Desktop (setembro de 2026 ou mais novo) para atualizar e converta de novo."))

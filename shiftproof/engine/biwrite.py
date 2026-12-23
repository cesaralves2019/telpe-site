"""Shiftproof BI writers: the neutral model (see biread.py) written as a Power BI project (PBIP: TMDL
semantic model + PBIR report) or as a Tableau workbook (.twb).

Both writers take a *plan*: the model with every name already decided and every formula already
translated (bi.py builds it). Nothing is decided here; this file only spells the formats.
"""
from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import re
import textwrap
import zlib
from xml.sax.saxutils import escape as _xesc


def _guid(*parts):
    h = hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return f"{h[:8]}-{h[8:12]}-4{h[13:16]}-a{h[17:20]}-{h[20:32]}"


def _id20(*parts):
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:20]


# ====================================================================== Power BI project
def tq(name):
    """A TMDL name: quoted when it is not a plain word."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
        return name
    return "'" + (name or "").replace("'", "''") + "'"


def _mstr(s):
    # line breaks as M escapes: a SQL query stays one line of the TMDL expression
    return '"' + (s or "").replace('"', '""').replace("\r\n", "\n").replace("\n", "#(lf)").replace("\t", "#(tab)") + '"'


M_TYPE = {"string": "type text", "integer": "Int64.Type", "real": "type number", "date": "type date", "datetime": "type datetime", "boolean": "type logical"}
TMDL_TYPE = {"string": "string", "integer": "int64", "real": "double", "date": "dateTime", "datetime": "dateTime", "boolean": "boolean"}


def csv_sep(text):
    """The separator of a text file, from its header line."""
    head = (text or "").split("\n", 1)[0]
    return max(",;\t|", key=head.count)


def csv_name(src, table):
    return re.split(r"[\\/]", src.get("file") or "")[-1] or re.sub(r'[\\/:*?"<>|]+', "_", table) + ".csv"


def _m_embedded(text, fname):
    """A text file carried inside the query (compressed, the way Power BI stores Enter Data), so the report has
    its numbers on any machine. Power Query takes no relative path, so the file itself cannot be pointed at."""
    z = zlib.compressobj(9, zlib.DEFLATED, -15)
    b64 = base64.b64encode(z.compress(text.encode("utf-8")) + z.flush()).decode("ascii")
    opts = f"[Delimiter = {_mstr(csv_sep(text))}, Encoding = 65001, QuoteStyle = QuoteStyle.Csv]"
    return (f"// The data of {fname} is inside this query. To read the file instead, use this as Source, with your folder:\n"
            f"    // Csv.Document(File.Contents(\"C:\\folder\\data\\{fname}\"), {opts})\n"
            f"    Source", f"Csv.Document(Binary.Decompress(Binary.FromText(\"{b64}\", BinaryEncoding.Base64), Compression.Deflate), {opts})")


def m_source(table, notes):
    """The Power Query (M) for one table, from where Tableau read it. Returns M text."""
    s = table["src"]
    cls = s.get("cls", "")
    name = s.get("table") or table["name"]
    server = s.get("server") or "SERVER"
    if s.get("port") and s.get("server") and cls in ("postgres", "redshift", "mysql"):
        server = f"{s['server']}:{s['port']}"
    db = s.get("db") or "DATABASE"
    schema = s.get("schema")
    sql = s.get("sql") if s.get("kind") == "sql" else None
    typed = ", ".join("{" + _mstr(c["source"]) + ", " + M_TYPE.get(c["type"], "type any") + "}" for c in table["columns"])
    renames = ", ".join("{" + _mstr(c["source"]) + ", " + _mstr(c["name"]) + "}" for c in table["columns"] if c["source"] != c["name"])
    steps = []

    def nav(expr):
        steps.append(("Data", expr))

    if cls in ("sqlserver", "azure_sqldb", "azure_sql_dw", "azure_synapse"):
        if sql:
            steps.append(("Source", f"Sql.Database({_mstr(server)}, {_mstr(db)}, [Query = {_mstr(sql)}])"))
        else:
            steps.append(("Source", f"Sql.Database({_mstr(server)}, {_mstr(db)})"))
            nav(f"Source{{[Schema = {_mstr(schema or 'dbo')}, Item = {_mstr(name)}]}}[Data]")
    elif cls in ("postgres", "mysql", "oracle", "teradata"):
        fn = {"postgres": "PostgreSQL.Database", "mysql": "MySQL.Database", "oracle": "Oracle.Database", "teradata": "Teradata.Database"}[cls]
        args = _mstr(server) if cls in ("oracle", "teradata") else f"{_mstr(server)}, {_mstr(db)}"
        steps.append(("Source", f"{fn}({args})"))
        if sql:
            steps.append(("Data", f"Value.NativeQuery(Source, {_mstr(sql)}, null, [EnableFolding = true])"))
        else:
            nav(f"Source{{[Schema = {_mstr(schema or ('public' if cls == 'postgres' else db))}, Item = {_mstr(name)}]}}[Data]")
    elif cls == "redshift":
        steps.append(("Source", f"AmazonRedshift.Database({_mstr(server)}, {_mstr(db)})"))
        if sql:
            steps.append(("Data", f"Value.NativeQuery(Source, {_mstr(sql)}, null, [EnableFolding = true])"))
        else:
            steps.append(("Schema", f"Source{{[Name = {_mstr(schema or 'public')}]}}[Data]"))
            nav(f"Schema{{[Name = {_mstr(name)}]}}[Data]")
    elif cls == "snowflake":
        steps.append(("Source", f"Snowflake.Databases({_mstr(server)}, {_mstr(s.get('warehouse') or 'WAREHOUSE')})"))
        steps.append(("Database", f"Source{{[Name = {_mstr(db)}, Kind = \"Database\"]}}[Data]"))
        if sql:
            steps.append(("Data", f"Value.NativeQuery(Database, {_mstr(sql)}, null, [EnableFolding = true])"))
        else:
            steps.append(("Schema", f"Database{{[Name = {_mstr(schema or 'PUBLIC')}, Kind = \"Schema\"]}}[Data]"))
            nav(f"Schema{{[Name = {_mstr(name)}, Kind = \"Table\"]}}[Data]")
    elif cls == "bigquery":
        steps.append(("Source", "GoogleBigQuery.Database()"))
        steps.append(("Project", f"Source{{[Name = {_mstr(s.get('project') or db or 'PROJECT')}]}}[Data]"))
        if sql:
            steps.append(("Data", f"Value.NativeQuery(Project, {_mstr(sql)}, null, [EnableFolding = true])"))
        else:
            steps.append(("Dataset", f"Project{{[Name = {_mstr(schema or 'DATASET')}, Kind = \"Schema\"]}}[Data]"))
            nav(f"Dataset{{[Name = {_mstr(name)}, Kind = \"Table\"]}}[Data]")
    elif cls == "databricks":
        steps.append(("Source", f"Databricks.Catalogs({_mstr(server)}, {_mstr(s.get('http_path') or 'HTTP_PATH')}, [Catalog = null, Database = null])"))
        steps.append(("Catalog", f"Source{{[Name = {_mstr(db or 'hive_metastore')}, Kind = \"Database\"]}}[Data]"))
        steps.append(("Schema", f"Catalog{{[Name = {_mstr(schema or 'default')}, Kind = \"Schema\"]}}[Data]"))
        nav(f"Schema{{[Name = {_mstr(name)}, Kind = \"Table\"]}}[Data]")
        if sql:
            notes.append(("review", f"'{table['name']}' reads custom SQL from Databricks: the table navigation was written, put the query back as a native query.",
                          f"'{table['name']}' lê SQL customizado do Databricks: a navegação da tabela foi escrita, recoloque a consulta como consulta nativa."))
    elif cls in ("excel-direct", "excel"):
        path = s.get("file") or "C:\\path\\file.xlsx"
        sheet = name.rstrip("$")
        steps.append(("Source", f"Excel.Workbook(File.Contents({_mstr(path)}), null, true)"))
        steps.append(("Sheet", f"Source{{[Item = {_mstr(sheet)}, Kind = \"Sheet\"]}}[Data]"))
        steps.append(("Data", "Table.PromoteHeaders(Sheet, [PromoteAllScalars = true])"))
        notes.append(("review", f"'{table['name']}' reads the Excel file {path}: check the path on the machine that refreshes the model.",
                      f"'{table['name']}' lê o arquivo Excel {path}: confira o caminho na máquina que atualiza o modelo."))
    elif cls in ("textscan", "csv") and s.get("data") is not None:
        fname = csv_name(s, table["name"])
        steps.append(_m_embedded(s["data"], fname))
        steps.append(("Data", "Table.PromoteHeaders(Source, [PromoteAllScalars = true])"))
        notes.append(("auto", f"'{table['name']}' carries the data of {fname} inside the project, with a copy of the file in the data folder.",
                      f"'{table['name']}' leva os dados de {fname} dentro do projeto, com uma cópia do arquivo na pasta data."))
    elif cls in ("textscan", "csv"):
        path = "/".join(x for x in (s.get("dir"), s.get("file") or name) if x) or "C:\\path\\file.csv"
        steps.append(("Source", f"Csv.Document(File.Contents({_mstr(path)}), [Delimiter = \",\", Encoding = 65001, QuoteStyle = QuoteStyle.Csv])"))
        steps.append(("Data", "Table.PromoteHeaders(Source, [PromoteAllScalars = true])"))
        notes.append(("review", f"'{table['name']}' reads the text file {path}: check the path and the delimiter.",
                      f"'{table['name']}' lê o arquivo de texto {path}: confira o caminho e o delimitador."))
    else:
        # no connection to carry (an extract, a published source, a connector we do not map): an empty typed table
        # keeps every measure and visual valid until a person points it at the data
        cols = ", ".join(f"#\"{c['source']}\" = {M_TYPE.get(c['type'], 'type any').replace('Int64.Type', 'Int64.Type')}" for c in table["columns"]) or "Column1 = type text"
        steps.append(("Source", f"#table(type table [{cols}], {{}})"))
        label = cls or s.get("kind") or "unknown"
        notes.append(("manual", f"'{table['name']}' comes from a source that cannot be carried over ({label}). The table was created empty with the right columns: open Transform data and point it at the real source.",
                      f"'{table['name']}' vem de uma fonte que não dá para levar ({label}). A tabela foi criada vazia com as colunas certas: abra Transformar dados e aponte para a fonte real."))
        last = "Source"
        if renames:
            steps.append(("Renamed", f"Table.RenameColumns({last}, {{{renames}}}, MissingField.Ignore)"))
        return _m_let(steps)
    last = steps[-1][0]
    if cls in ("excel-direct", "excel", "textscan", "csv") and typed:
        steps.append(("Typed", f"Table.TransformColumnTypes({last}, {{{typed}}}{', "en-US"' if s.get("data") is not None else ""})"))
        last = "Typed"
    if renames:
        steps.append(("Renamed", f"Table.RenameColumns({last}, {{{renames}}}, MissingField.Ignore)"))
    return _m_let(steps)


def _m_let(steps):
    body = ",\n".join(f"    {n} = {e}" for n, e in steps)
    return f"let\n{body}\nin\n    {steps[-1][0]}"


def _tmdl_expr(head, expr, depth):
    """`head = expr`, on one line or as an indented block (TMDL keeps the block two levels deeper)."""
    tabs = "\t" * depth
    expr = (expr or "").replace("\r\n", "\n").strip("\n")
    if "\n" not in expr:
        return f"{tabs}{head} = {expr}\n"
    inner = "\t" * (depth + 2)
    return f"{tabs}{head} =\n" + "".join(f"{inner}{ln}\n" if ln.strip() else "\n" for ln in expr.split("\n"))


def write_pbip(plan, with_report=True):
    """plan: {name, tables: [{name, columns, src, calc_columns: [{name, dax, format}], measures: [{name, dax, format, folder, desc}]}],
    rels, pages: [{name, w, h, visuals: [...]}]}. Returns ([{path, content}], notes)."""
    # the name repeats along every path: kept short, because Windows refuses to extract paths over 260 characters
    name = re.sub(r'[\\/:*?"<>|]+', "_", plan["name"])[:40].strip(" .") or "Report"
    sm = f"{name}.SemanticModel"
    rp = f"{name}.Report"
    files, notes = [], []
    add = lambda path, content: files.append({"path": path, "content": content})
    js = lambda obj: json.dumps(obj, indent=2, ensure_ascii=False)
    used = set()

    def tmdl_path(folder, label):
        """One file per table or role. Two names that differ only by case or by a character Windows
        forbids would land on the same file there, and one would be lost."""
        base = re.sub(r'[\\/:*?"<>|]+', "_", label)[:80]
        path, k = f"{sm}/definition/{folder}/{base}.tmdl", 2
        while path.lower() in used:
            path, k = f"{sm}/definition/{folder}/{base} {k}.tmdl", k + 1
        used.add(path.lower())
        return path
    platform = lambda typ: js({"$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/platformProperties/2.0.0/schema.json",
                               "metadata": {"type": typ, "displayName": name}, "config": {"version": "2.0", "logicalId": _guid(name, typ)}})
    # ---------------- semantic model
    add(f"{sm}/.platform", platform("SemanticModel"))
    add(f"{sm}/definition.pbism", js({"$schema": PBISM_SCHEMA, "version": "4.0", "settings": {}}))
    add(f"{sm}/definition/database.tmdl", "database\n\tcompatibilityLevel: 1567\n\n")
    model = "model Model\n\tculture: en-US\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n\tsourceQueryCulture: en-US\n\tdataAccessOptions\n\t\tlegacyRedirects\n\t\treturnErrorValuesAsNull\n\n"
    model += "annotation __PBI_TimeIntelligenceEnabled = 0\n\n"
    model += "annotation PBI_ProTooling = [\"DevMode\"]\n\n"
    for t in plan["tables"]:
        model += f"ref table {tq(t['name'])}\n"
    model += "\nref cultureInfo en-US\n\n"
    add(f"{sm}/definition/model.tmdl", model)
    add(f"{sm}/definition/cultures/en-US.tmdl", "cultureInfo en-US\n\n")
    for t in plan["tables"]:
        out = f"table {tq(t['name'])}\n\tlineageTag: {_guid(name, 't', t['name'])}\n\n"
        for m in t.get("measures", []):
            if m.get("desc"):
                out += "".join(f"\t/// {ln}\n" for ln in m["desc"].split("\n") if ln.strip())
            out += _tmdl_expr(f"measure {tq(m['name'])}", m["dax"], 1)
            if m.get("format"):
                out += f"\t\tformatString: {m['format']}\n"
            if m.get("folder"):
                out += f"\t\tdisplayFolder: {m['folder']}\n"
            out += f"\t\tlineageTag: {_guid(name, 'm', m['name'])}\n\n"
        for c in t["columns"]:
            out += f"\tcolumn {tq(c['name'])}\n\t\tdataType: {TMDL_TYPE.get(c['type'], 'string')}\n"
            if c.get("hidden"):
                out += "\t\tisHidden\n"
            if c["type"] == "date":
                out += "\t\tformatString: Short Date\n"
            elif c["type"] == "datetime":
                out += "\t\tformatString: General Date\n"
            elif c["type"] == "integer":
                out += "\t\tformatString: 0\n"
            elif c.get("format"):
                out += f"\t\tformatString: {c['format']}\n"
            if c.get("geo"):
                out += f"\t\tdataCategory: {c['geo']}\n"
            out += f"\t\tlineageTag: {_guid(name, 'c', t['name'], c['name'])}\n"
            # explicit measures carry every aggregation: a column never sums itself by accident
            out += "\t\tsummarizeBy: none\n"
            out += f"\t\tsourceColumn: {c['source'] if t['src'].get('kind') == 'calc' else c['name']}\n\n"
            if c.get("whatif"):
                # what Power BI writes for Modeling > New parameter: the column is the slicer of a what-if parameter
                out += "\t\textendedProperty ParameterMetadata =\n\t\t\t\t{\n\t\t\t\t  \"version\": 0\n\t\t\t\t}\n\n"
            out += "\t\tannotation SummarizationSetBy = User\n\n"
        for c in t.get("calc_columns", []):
            out += _tmdl_expr(f"column {tq(c['name'])}", c["dax"], 1)
            if c.get("format"):
                out += f"\t\tformatString: {c['format']}\n"
            out += f"\t\tlineageTag: {_guid(name, 'cc', t['name'], c['name'])}\n\t\tsummarizeBy: none\n\n\t\tannotation SummarizationSetBy = User\n\n"
        if t["src"].get("kind") == "calc":
            # a calculated table (what-if parameters): DAX, no data source
            out += f"\tpartition {tq(t['name'])} = calculated\n\t\tmode: import\n"
            out += _tmdl_expr("source", t["src"]["dax"], 2)
            out += "\n\tannotation PBI_Id = " + _guid(name, "pid", t["name"]).replace("-", "") + "\n\n"
            add(tmdl_path("tables", t["name"]), out)
            continue
        tnotes = []
        m = m_source(t, tnotes)
        for lv, en, pt in tnotes:
            notes.append({"level": lv, "area": "source", "en": en, "pt": pt, "where": t["name"]})
        out += f"\tpartition {tq(t['name'])} = m\n\t\tmode: import\n"
        out += _tmdl_expr("source", m, 2)
        out += "\n\tannotation PBI_ResultType = Table\n\n"
        add(tmdl_path("tables", t["name"]), out)
    if plan["rels"]:
        rel = ""
        for r in plan["rels"]:
            rel += f"relationship {_guid(name, 'r', r['from'], r['to'])}\n"
            if r.get("both"):
                rel += "\tcrossFilteringBehavior: bothDirections\n"
            if not r.get("active", True):
                rel += "\tisActive: false\n"
            if r.get("m2m"):
                rel += "\ttoCardinality: many\n"
            rel += f"\tfromColumn: {tq(r['from'][0])}.{tq(r['from'][1])}\n\ttoColumn: {tq(r['to'][0])}.{tq(r['to'][1])}\n\n"
        add(f"{sm}/definition/relationships.tmdl", rel)
    for r in plan.get("roles") or []:
        # row-level security: one file per role, as Power BI Desktop saves it
        out = f"role {tq(r['name'])}\n\tmodelPermission: read\n\n"
        for table, dax in r["perms"]:
            out += _tmdl_expr(f"tablePermission {tq(table)}", dax, 1)
        out += f"\n\tannotation PBI_Id = {_guid(name, 'role', r['name']).replace('-', '')}\n"
        add(tmdl_path("roles", r["name"]), out)
    # ---------------- report
    add(f"{name}.pbip", js({"$schema": PBIP_SCHEMA, "version": "1.0", "artifacts": [{"report": {"path": rp}}], "settings": {"enableAutoRecovery": True}}))
    add(f"{rp}/.platform", platform("Report"))
    add(f"{rp}/definition.pbir", js({"$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definitionProperties/2.0.0/schema.json",
                                    "version": "4.0", "datasetReference": {"byPath": {"path": f"../{sm}"}}}))
    add(f"{rp}/definition/version.json", js({"$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/versionMetadata/1.0.0/schema.json", "version": "2.0.0"}))
    add(f"{rp}/definition/report.json", js({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/report/1.3.0/schema.json",
        "layoutOptimization": "None",
        "themeCollection": {"baseTheme": {"name": "CY24SU10", "reportVersionAtImport": "5.61", "type": "SharedResources"}},
        "resourcePackages": [{"name": "SharedResources", "type": "SharedResources", "items": [{"name": "CY24SU10", "path": "BaseThemes/CY24SU10.json", "type": "BaseTheme"}]}],
        "settings": {"useStylableVisualContainerHeader": True, "defaultFilterActionIsDataFilter": True, "defaultDrillFilterOtherVisuals": True,
                     "allowChangeFilterTypes": True, "allowInlineExploration": True, "useEnhancedTooltips": True}}))
    add(f"{rp}/StaticResources/SharedResources/BaseThemes/CY24SU10.json", js(BASE_THEME))
    pages = plan["pages"] if with_report else []
    if not pages:
        pages = [{"name": "Page 1", "w": 1280, "h": 720, "visuals": []}]
    order = []
    for pi, page in enumerate(pages):
        pid = _id20(name, "page", pi, page["name"])
        order.append(pid)
        add(f"{rp}/definition/pages/{pid}/page.json", js({
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/page/1.4.0/schema.json",
            "name": pid, "displayName": page["name"][:50] or f"Page {pi + 1}", "displayOption": "FitToPage",
            "height": int(page["h"]), "width": int(page["w"])}))
        for vi, v in enumerate(page["visuals"]):
            vid = _id20(name, "visual", pi, vi, v.get("title", ""))
            add(f"{rp}/definition/pages/{pid}/visuals/{vid}/visual.json", js(_pbir_visual(v, vid, vi)))
    add(f"{rp}/definition/pages/pages.json", js({"$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/pagesMetadata/1.0.0/schema.json",
                                                 "pageOrder": order, "activePageName": order[0]}))
    for path, text in {f"data/{csv_name(t['src'], t['name'])}": t["src"]["data"] for t in plan["tables"] if t["src"].get("data") is not None}.items():
        add(path, text)
    add(README_NAME, README_TEXT.format(pbip=f"{name}.pbip", report=rp, model=sm))
    problems = check_pbip(files)
    if problems:
        raise ValueError("the Power BI project came out incomplete, so it was not delivered: " + "; ".join(problems[:5]))
    return files, notes


PBIP_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/pbip/pbipProperties/1.0.0/schema.json"
PBISM_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/item/semanticModel/definitionProperties/1.0.0/schema.json"
README_NAME = "READ ME FIRST - LEIA PRIMEIRO.txt"
README_TEXT = """HOW TO OPEN THIS IN POWER BI DESKTOP

1. Extract the whole .zip first (right-click > Extract All). Do not open {pbip} from inside the .zip.
2. Keep these three together, in the same folder:
     {pbip}
     {report}
     {model}
3. Open {pbip}.

"Required artifact is missing in ... definition.pbir" means Power BI got the .pbip file without the folders
next to it: it was opened inside the .zip, or moved out on its own.


COMO ABRIR NO POWER BI DESKTOP

1. Primeiro extraia o .zip inteiro (botão direito > Extrair Tudo). Não abra o {pbip} de dentro do .zip.
2. Mantenha estes três juntos, na mesma pasta:
     {pbip}
     {report}
     {model}
3. Abra o {pbip}.

"Required artifact is missing in ... definition.pbir" quer dizer que o Power BI recebeu o arquivo .pbip sem as
pastas ao lado: ele foi aberto dentro do .zip ou movido sozinho.
"""

# what Microsoft's published JSON schemas mark as required, by file name
PBIP_REQUIRED = {
    ".pbip": ("$schema", "version", "artifacts"), "definition.pbir": ("$schema", "version", "datasetReference"),
    "definition.pbism": ("$schema", "version"), ".platform": ("$schema", "metadata", "config"),
    "version.json": ("$schema", "version"), "report.json": ("$schema", "layoutOptimization", "themeCollection"),
    "pages.json": ("$schema",), "page.json": ("$schema", "name", "displayName", "displayOption"),
    "visual.json": ("$schema", "name", "position"),
}


def check_pbip(files):
    """Is the project whole? Follows every reference from the .pbip down, the way Power BI Desktop does, and
    returns what is missing or broken as a list of sentences (empty: nothing)."""
    text, bad, lower = {}, [], set()
    for f in files:
        if f["path"].lower() in lower:
            bad.append(f"{f['path']} is written twice")
        lower.add(f["path"].lower())
        text[f["path"]] = f["content"]
    data = {}
    for p, c in text.items():
        kind = next((k for k in PBIP_REQUIRED if p.rsplit("/", 1)[-1] == k or (k == ".pbip" and p.endswith(k))), None)
        if not kind and not p.endswith(".json"):
            continue
        try:
            data[p] = json.loads(c)
        except ValueError:
            data[p] = {}
            bad.append(f"{p} is not valid JSON")
            continue
        bad += [f"{p} has no {k}" for k in PBIP_REQUIRED.get(kind, ()) if k not in data[p]]

    def need(path):
        if path not in text:
            bad.append(f"{path} is missing")
        return path in text

    shortcuts = [p for p in text if p.endswith(".pbip")]
    if not shortcuts:
        bad.append("the .pbip file is missing")
    for sc in shortcuts:
        for a in data[sc].get("artifacts", []):
            rp = a.get("report", {}).get("path", "")
            for x in (".platform", "definition/version.json", "definition/report.json"):
                need(f"{rp}/{x}")
            if need(f"{rp}/definition.pbir"):
                rel = data[f"{rp}/definition.pbir"].get("datasetReference", {}).get("byPath", {}).get("path", "")
                sm = posixpath.normpath(posixpath.join(rp, rel))
                for x in (".platform", "definition.pbism", "definition/database.tmdl"):
                    need(f"{sm}/{x}")
                if need(f"{sm}/definition/model.tmdl"):
                    refs = re.findall(r"^ref table (.+)$", text[f"{sm}/definition/model.tmdl"], re.M)
                    made = [re.match(r"table (.+)", c).group(1) for p, c in text.items() if p.startswith(f"{sm}/definition/tables/")]
                    bad += [f"the file of table {t} is missing" for t in refs if t not in made]
                    for cul in re.findall(r"^ref cultureInfo (.+)$", text[f"{sm}/definition/model.tmdl"], re.M):
                        need(f"{sm}/definition/cultures/{cul}.tmdl")
            for pk in data.get(f"{rp}/definition/report.json", {}).get("resourcePackages", []):
                for it in pk.get("items", []):
                    need(f"{rp}/StaticResources/{pk['name']}/{it['path']}")
            pages = f"{rp}/definition/pages"
            if need(f"{pages}/pages.json"):
                order = data[f"{pages}/pages.json"].get("pageOrder", [])
                for pid in order:
                    if need(f"{pages}/{pid}/page.json") and data[f"{pages}/{pid}/page.json"].get("name") != pid:
                        bad.append(f"{pages}/{pid}/page.json has another page's name")
                for p in text:
                    if p.startswith(pages + "/") and p != f"{pages}/pages.json" and p.split("/")[3] not in order:
                        bad.append(f"{p} belongs to no page")
    return bad


BASE_THEME = {
    "name": "CY24SU10",
    "dataColors": ["#118DFF", "#12239E", "#E66C37", "#6B007B", "#E044A7", "#744EC2", "#D9B300", "#D64550", "#197278", "#1AAB40"],
    "foreground": "#252423", "foregroundNeutralSecondary": "#605E5C", "foregroundNeutralTertiary": "#B3B0AD",
    "background": "#FFFFFF", "backgroundLight": "#F3F2F1", "backgroundNeutral": "#C8C6C4", "tableAccent": "#118DFF",
    "good": "#1AAB40", "neutral": "#D9B300", "bad": "#D64554", "maximum": "#118DFF", "center": "#D9B300", "minimum": "#DEEFFF", "null": "#FF7F48",
}


def _lit(s):
    return {"expr": {"Literal": {"Value": s}}}


def _field(u):
    """{table, name, measure} -> PBIR field expression and query reference."""
    src = {"Expression": {"SourceRef": {"Entity": u["table"]}}, "Property": u["name"]}
    return ({"Measure": src} if u.get("measure") else {"Column": src}), f"{u['table']}.{u['name']}"


def _proj(us):
    out = []
    names = {u["name"] for u in us if not u.get("visual")}
    for i, u in enumerate(us):
        if u.get("visual"):
            # a Tableau table calculation: its base measures, then the visual calculation that reads them
            for b in u["visual"]["bases"]:
                if b["name"] not in names:
                    names.add(b["name"])
                    f, ref = _field(b)
                    out.append({"field": f, "queryRef": ref, "nativeQueryRef": b["name"], "hidden": True})
            out.append({"field": {"NativeVisualCalculation": {"Language": "dax", "Expression": u["visual"]["expr"], "Name": u["name"]}},
                        "queryRef": "select" if i == 0 else f"select{i}", "nativeQueryRef": u["name"]})
            continue
        f, ref = _field(u)
        p = {"field": f, "queryRef": ref, "nativeQueryRef": u["name"]}
        if not u.get("measure"):
            p["active"] = True
        out.append(p)
    return {"projections": out}


def _value_literal(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dict) and "date" in v:
        return f"datetime'{v['date']}T00:00:00'"
    if isinstance(v, int):
        return f"{v}L"
    if isinstance(v, float):
        return f"{v}D"
    return "'" + str(v).replace("'", "''") + "'"


def _pbir_filter(f, i):
    u = f["field"]
    fe, _ref = _field(u)
    out = {"name": _id20("filter", u["table"], u["name"], i), "field": fe, "type": "Categorical", "howCreated": "User"}
    if f.get("values") is not None:
        alias = (u["table"][:1] or "t").lower()
        col = {"Column": {"Expression": {"SourceRef": {"Source": alias}}, "Property": u["name"]}}
        cond = {"In": {"Expressions": [col], "Values": [[{"Literal": {"Value": _value_literal(v)}}] for v in f["values"]]}}
        if f.get("exclude"):
            cond = {"Not": {"Expression": cond}}
        out["filter"] = {"Version": 2, "From": [{"Name": alias, "Entity": u["table"], "Type": 0}], "Where": [{"Condition": cond}]}
    return out


def _pbir_visual(v, vid, z):
    x, y, w, h = v["box"]
    out = {"$schema": "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.0.0/schema.json",
           "name": vid, "position": {"x": round(x, 2), "y": round(y, 2), "z": z * 1000, "height": round(h, 2), "width": round(w, 2), "tabOrder": z * 1000}}
    if v["type"] == "textbox":
        out["visual"] = {"visualType": "textbox", "objects": {"general": [{"properties": {"paragraphs": [
            {"textRuns": [{"value": ln, "textStyle": {"fontSize": v.get("size", "12pt")}}]} for ln in (v.get("text") or "").split("\n")]}}]},
            "drillFilterOtherVisuals": True}
        return out
    vis = {"visualType": v["type"], "query": {"queryState": {role: _proj(us) for role, us in v["roles"].items() if us}}}
    if v.get("title"):
        vis["visualContainerObjects"] = {"title": [{"properties": {"show": _lit("true"), "text": _lit("'" + v["title"].replace("'", "''") + "'")}}]}
    vis["drillFilterOtherVisuals"] = True
    out["visual"] = vis
    if v.get("filters"):
        out["filterConfig"] = {"filters": [_pbir_filter(f, i) for i, f in enumerate(v["filters"])]}
    return out


# ====================================================================== Tableau workbook
def xa(s):
    """An XML attribute value in single quotes, the way Tableau writes them."""
    return "'" + _xesc(str(s), {"'": "&apos;", '"': "&quot;", "\n": "&#10;", "\r": "&#13;", "\t": "&#9;"}) + "'"


def tb(name):
    return "[" + str(name).replace("]", "]]") + "]"


T_REMOTE = {"integer": "20", "real": "5", "string": "130", "date": "7", "datetime": "135", "boolean": "11"}
T_AGGDEF = {"integer": "Sum", "real": "Sum", "string": "Count", "date": "Year", "datetime": "Year", "boolean": "Count"}
T_ROLE = {"integer": ("measure", "quantitative"), "real": ("measure", "quantitative"), "string": ("dimension", "nominal"),
          "date": ("dimension", "ordinal"), "datetime": ("dimension", "ordinal"), "boolean": ("dimension", "nominal")}
T_GEOROLE = {"Country": "[Country].[ISO3166_2]", "StateOrProvince": "[State].[Name]", "City": "[City].[Name]", "PostalCode": "[ZipCode].[Name]",
             "County": "[County].[Name]", "Latitude": "[Geographical].[Latitude]", "Longitude": "[Geographical].[Longitude]"}
T_CONN = {"sqlserver": "sqlserver", "postgres": "postgres", "mysql": "mysql", "oracle": "oracle", "snowflake": "snowflake", "bigquery": "bigquery",
          "redshift": "redshift", "databricks": "databricks", "teradata": "teradata", "athena": "athena", "excel-direct": "excel-direct", "textscan": "textscan"}
T_DERIV = {"sum": ("sum", "Sum"), "avg": ("avg", "Avg"), "count": ("cnt", "Count"), "countd": ("ctd", "CountD"), "min": ("min", "Min"), "max": ("max", "Max"),
           "median": ("med", "Median"), "stdev": ("std", "Stdev"), "var": ("var", "Var")}
T_DATEDERIV = {"year": ("yr", "Year", "ok"), "quarter": ("qr", "Quarter", "ok"), "month": ("mn", "Month", "ok"), "day": ("dy", "Day", "ok"),
               "week": ("wk", "Week", "ok"), "tmonth": ("tmn", "Month-Trunc", "qk"), "tyear": ("tyr", "Year-Trunc", "qk"), "tday": ("tdy", "Day-Trunc", "qk")}


def _conn_xml(cls, s):
    if cls == "excel-direct":
        return f"<connection class='excel-direct' cleaning='no' compat='no' dataRefreshTime='' filename={xa(s.get('file') or 'file.xlsx')} interpretationMode='0' password='' server='' validate='no' />"
    if cls == "textscan":
        f = s.get("file") or "data.csv"
        d, fn = (f.rsplit("/", 1) + [""])[:2] if "/" in f else (s.get("dir") or "", f)
        return f"<connection class='textscan' directory={xa(d)} filename={xa(fn)} password='' server='' />"
    attrs = f"class={xa(cls)} dbname={xa(s.get('db') or '')} server={xa(s.get('server') or '')} username=''"
    if cls == "snowflake":
        attrs += f" schema={xa(s.get('schema') or '')} warehouse={xa(s.get('warehouse') or '')}"
    if cls == "sqlserver":
        attrs += " authentication='sspi'"
    if s.get("port"):
        attrs += f" port={xa(s['port'])}"
    return f"<connection {attrs} />"


def _param_xml(p):
    """One Tableau parameter: {id, caption, type, value (Tableau literal), range: {min, max, step} | list: [literals]}."""
    role = "measure" if p["type"] in ("integer", "real") else "dimension"
    typ = "quantitative" if role == "measure" else "nominal"
    dom = "range" if p.get("range") else ("list" if p.get("list") else "any")
    out = (f"      <column caption={xa(p['caption'])} datatype={xa(p['type'])} name={xa(tb(p['id']))} param-domain-type={xa(dom)} role={xa(role)} type={xa(typ)} value={xa(p['value'])}>\n"
           f"        <calculation class='tableau' formula={xa(p['value'])} />\n")
    if p.get("range"):
        r = p["range"]
        out += f"        <range granularity={xa(str(r['step']))} max={xa(str(r['max']))} min={xa(str(r['min']))} />\n"
    elif p.get("list"):
        out += "        <members>\n" + "".join(f"          <member value={xa(v)} />\n" for v in p["list"]) + "        </members>\n"
    return out + "      </column>"


def write_twb(plan, with_sheets=True):
    """plan: {name, ds, tables: [{name, id, columns: [{name (source), local, type, geo, hidden}], src}], rels: [{from: (t, local), to: (t, local)}],
    calcs: [{id, caption, formula, type, role}], sheets: [...], dashboards: [...]}. Returns ([{path, content}], notes)."""
    notes = []
    dsn = "federated." + _id20(plan["name"], "ds")[:28]
    L = []
    w = L.append
    w("<?xml version='1.0' encoding='utf-8' ?>\n")
    w("<!-- written by Shiftproof -->")
    w("<workbook original-version='18.1' source-build='2024.2.0 (20242.24.0613.1930)' source-platform='win' version='18.1' xmlns:user='http://www.tableausoftware.com/xml/user'>")
    w("  <document-format-change-manifest>\n    <ObjectModelEncapsulateLegacy />\n    <ObjectModelTableType />\n    <SchemaViewerObjectModel />\n    <SheetIdentifierTracking />\n    <WindowsPersistSimpleIdentifiers />\n  </document-format-change-manifest>")
    w("  <preferences>\n    <preference name='ui.encoding.shelf.height' value='24' />\n    <preference name='ui.shelf.height' value='26' />\n  </preferences>")
    w("  <datasources>")
    params = plan.get("params") or []
    pcols = {}
    for p in params:
        pcols[p["id"]] = _param_xml(p)
    if params:
        # what-if parameters of Power BI: Tableau keeps parameters in a data source of their own
        w("    <datasource hasconnection='false' inline='true' name='Parameters' version='18.1'>\n      <aliases enabled='yes' />")
        for p in params:
            w(pcols[p["id"]])
        w("    </datasource>")
    w(f"    <datasource caption={xa(plan['ds'])} inline='true' name={xa(dsn)} version='18.1'>")
    w("      <connection class='federated'>")
    # one named connection per distinct place the data lives
    conns, order = {}, []
    for t in plan["tables"]:
        s = t["src"]
        cls = T_CONN.get(s.get("cls", ""))
        if not cls:
            # nothing to connect to (web, OData, a calculated table...): a CSV placeholder the person replaces
            cls = "textscan"
            t["_placeholder"] = True
            s = {"file": t["name"] + ".csv"}
            label = t["src"].get("cls") or t["src"].get("kind") or "unknown"
            notes.append({"level": "manual", "area": "source", "where": t["name"],
                          "en": f"'{t['name']}' comes from a source Tableau cannot be pointed at from here ({label}). It was written as a text file placeholder: replace the connection (Data > Replace Data Source) or export the table.",
                          "pt": f"'{t['name']}' vem de uma fonte que não dá para apontar no Tableau daqui ({label}). Foi escrita como um arquivo de texto provisório: troque a conexão (Dados > Substituir fonte de dados) ou exporte a tabela."})
        if s.get("data") is not None:
            # the file travels in the packaged workbook: Tableau resolves the path from the workbook itself
            s["file"] = f"Data/{re.sub(r'[^A-Za-z0-9_-]+', '_', plan['name'])[:40]}/{csv_name(s, t['name'])}"
        key = (cls, s.get("server", ""), s.get("db", ""), s.get("file", "") if cls in ("excel-direct", "textscan") else "", s.get("warehouse", ""))
        if key not in conns:
            conns[key] = (f"{cls}.{_id20(*key)[:28]}", cls, s)
            order.append(key)
        t["_conn"] = conns[key][0]
        t["_cls"] = cls
    w("        <named-connections>")
    for key in order:
        cname, cls, s = conns[key]
        cap = s.get("server") or s.get("file") or cls
        w(f"          <named-connection caption={xa(cap)} name={xa(cname)}>\n            {_conn_xml(cls, s)}\n          </named-connection>")
    w("        </named-connections>")

    def relation(t, pad):
        s = t["src"]
        cols = "".join(f"\n{pad}    <column datatype={xa(c['type'])} name={xa(c['name'])} ordinal='{i}' />" for i, c in enumerate(t["columns"]))
        fmt = f" character-set='UTF-8' locale='en_US' separator={xa(csv_sep(s['data']))}" if s.get("data") is not None else ""
        colblock = f"\n{pad}  <columns{fmt} header='yes' outcome='6'>{cols}\n{pad}  </columns>\n{pad}" if t["_cls"] in ("excel-direct", "textscan") and cols else ""
        if s.get("kind") == "sql" and not t.get("_placeholder"):
            sql = _xesc((s.get("sql") or "").replace("<", "<<").replace(">", ">>"))
            return f"{pad}<relation connection={xa(t['_conn'])} name={xa(t['name'])} type='text'>{sql}</relation>"
        if t["_cls"] == "excel-direct":
            table = tb((s.get("table") or t["name"]).rstrip("$") + "$")
        elif t["_cls"] == "textscan":
            fn = (s.get("file") or t["name"] + ".csv").rsplit("/", 1)[-1]
            table = tb(re.sub(r"\.(\w+)$", r"#\1", fn))
        else:
            table = ".".join(tb(x) for x in (s.get("schema"), s.get("table") or t["name"]) if x)
        if colblock:
            return f"{pad}<relation connection={xa(t['_conn'])} name={xa(t['name'])} table={xa(table)} type='table'>{colblock}</relation>"
        return f"{pad}<relation connection={xa(t['_conn'])} name={xa(t['name'])} table={xa(table)} type='table' />"

    multi = len(plan["tables"]) > 1
    if multi:
        w("        <relation type='collection'>")
        for t in plan["tables"]:
            w(relation(t, "          "))
        w("        </relation>")
    else:
        w(relation(plan["tables"][0], "        "))
    w("        <cols>")
    for t in plan["tables"]:
        for c in t["columns"]:
            w(f"          <map key={xa(tb(c['local']))} value={xa(tb(t['name']) + '.' + tb(c['name']))} />")
    w("        </cols>")
    w("        <metadata-records>")
    for t in plan["tables"]:
        for i, c in enumerate(t["columns"]):
            w(f"          <metadata-record class='column'>\n            <remote-name>{_xesc(c['name'])}</remote-name>\n            <remote-type>{T_REMOTE.get(c['type'], '130')}</remote-type>\n"
              f"            <local-name>{_xesc(tb(c['local']))}</local-name>\n            <parent-name>{_xesc(tb(t['name']))}</parent-name>\n            <remote-alias>{_xesc(c['name'])}</remote-alias>\n"
              f"            <ordinal>{i}</ordinal>\n            <local-type>{c['type']}</local-type>\n            <aggregation>{T_AGGDEF.get(c['type'], 'Count')}</aggregation>\n            <contains-null>true</contains-null>\n"
              f"            <object-id>{_xesc(tb(t['id']))}</object-id>\n          </metadata-record>")
    w("        </metadata-records>")
    w("      </connection>")
    w("      <aliases enabled='yes' />")
    coldefs = {}

    def coldef(c, pad="      "):
        role, typ = T_ROLE.get(c["type"], ("dimension", "nominal"))
        if c.get("role"):
            role = c["role"]
            typ = "quantitative" if role == "measure" else ("ordinal" if c["type"] in ("date", "datetime", "integer", "real") else "nominal")
        a = f"datatype={xa(c['type'])} name={xa(tb(c['local']))} role={xa(role)} type={xa(typ)}"
        if c.get("caption"):
            a = f"caption={xa(c['caption'])} " + a
        if c.get("hidden"):
            a += " hidden='true'"
        if c.get("geo") in T_GEOROLE:
            a += f" semantic-role={xa(T_GEOROLE[c['geo']])}"
        if c.get("formula") is not None:
            return f"{pad}<column {a}>\n{pad}  <calculation class='tableau' formula={xa(c['formula'])} />\n{pad}</column>"
        return f"{pad}<column {a} />"

    allcols = []
    for t in plan["tables"]:
        for c in t["columns"]:
            allcols.append(dict(c))
    for c in plan["calcs"]:
        allcols.append({"local": c["id"], "caption": c["caption"], "type": c["type"], "role": c["role"], "formula": c["formula"], "hidden": c.get("hidden")})
    for c in sorted(allcols, key=lambda c: c["local"].lower()):
        coldefs[c["local"]] = c
        # plain columns need a <column> only when something about them is not the default
        if c.get("formula") is not None or c.get("geo") or c.get("hidden") or c.get("role"):
            w(coldef(c))
    for t in plan["tables"]:
        w(f"      <column caption={xa(t['name'])} datatype='table' name={xa('[__tableau_internal_object_id__].' + tb(t['id']))} role='measure' type='quantitative' />")
    w("      <layout dim-ordering='alphabetic' measure-ordering='alphabetic' show-structure='true' />")
    w("      <semantic-values>\n        <semantic-value key='[Country].[Name]' value='&quot;United States&quot;' />\n      </semantic-values>")
    w("      <object-graph>\n        <objects>")
    for t in plan["tables"]:
        w(f"          <object caption={xa(t['name'])} id={xa(t['id'])}>\n            <properties context=''>\n{relation(t, '              ')}\n            </properties>\n          </object>")
    w("        </objects>")
    if plan["rels"]:
        w("        <relationships>")
        ids = {t["name"]: t["id"] for t in plan["tables"]}
        for r in plan["rels"]:
            w(f"          <relationship>\n            <expression op='='>\n              <expression op={xa(tb(r['from'][1]))} />\n              <expression op={xa(tb(r['to'][1]))} />\n            </expression>\n"
              f"            <first-end-point object-id={xa(ids[r['from'][0]])} />\n            <second-end-point object-id={xa(ids[r['to'][0]])} />\n          </relationship>")
        w("        </relationships>")
    w("      </object-graph>")
    w("    </datasource>")
    w("  </datasources>")
    sheets = plan["sheets"] if with_sheets else []
    if not sheets:
        sheets = [{"name": "Sheet 1", "mark": "Automatic", "rows": [], "cols": [], "enc": {}, "filters": [], "title": ""}]
    ref = lambda inst: f"{tb(dsn)}.{tb(inst)}"

    def inst_of(u):
        """A field use -> (instance name, the column-instance element text)."""
        local = u["local"]
        c = coldefs.get(local, {"type": "string"})
        if u.get("measure"):
            return f"usr:{local}:qk", f"<column-instance column={xa(tb(local))} derivation='User' name={xa(tb(f'usr:{local}:qk'))} pivot='key' type='quantitative' />"
        if u.get("agg") in T_DERIV:
            pre, der = T_DERIV[u["agg"]]
            return f"{pre}:{local}:qk", f"<column-instance column={xa(tb(local))} derivation={xa(der)} name={xa(tb(f'{pre}:{local}:qk'))} pivot='key' type='quantitative' />"
        if u.get("date") in T_DATEDERIV:
            pre, der, suf = T_DATEDERIV[u["date"]]
            typ = "quantitative" if suf == "qk" else "ordinal"
            return f"{pre}:{local}:{suf}", f"<column-instance column={xa(tb(local))} derivation={xa(der)} name={xa(tb(f'{pre}:{local}:{suf}'))} pivot='key' type={xa(typ)} />"
        suf = "nk" if c.get("type") in ("string", "boolean") else "ok"
        typ = "nominal" if suf == "nk" else "ordinal"
        return f"none:{local}:{suf}", f"<column-instance column={xa(tb(local))} derivation='None' name={xa(tb(f'none:{local}:{suf}'))} pivot='key' type={xa(typ)} />"

    def member(v):
        if v is None:
            return "%null%"
        if isinstance(v, dict) and "date" in v:
            return f"#{v['date']}#"
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        return '"' + str(v) + '"'

    w("  <worksheets>")
    for sh in sheets:
        uses, insts = {}, {}
        deps = set()

        def reg(u):
            nm, xml = inst_of(u)
            insts[nm] = xml
            deps.add(u["local"])
            return nm

        def need(local, seen=None):
            # a calculation brings the fields its formula names
            seen = seen or set()
            if local in seen:
                return
            seen.add(local)
            deps.add(local)
            c = coldefs.get(local)
            if c and c.get("formula"):
                for m in re.finditer(r"\[((?:[^\]]|\]\])*)\]", c["formula"]):
                    nm = m.group(1).replace("]]", "]")
                    if nm in coldefs:
                        need(nm, seen)

        def shelf(us, sep):
            names = [ref(reg(u)) for u in us]
            if not names:
                return ""
            return names[0] if len(names) == 1 else "(" + f" {sep} ".join(names) + ")"

        rows_d = [u for u in sh["rows"] if not (u.get("measure") or u.get("agg"))]
        rows_m = [u for u in sh["rows"] if (u.get("measure") or u.get("agg"))]
        cols_d = [u for u in sh["cols"] if not (u.get("measure") or u.get("agg"))]
        cols_m = [u for u in sh["cols"] if (u.get("measure") or u.get("agg"))]
        mv = sh.get("measure_values") or []
        mv_names = [reg(u) for u in mv]

        def axis(dims, meas, names_here):
            parts = []
            d = shelf(dims, "/")
            if d:
                parts.append(d)
            if names_here:
                parts.append(f"{tb(dsn)}.[:Measure Names]")
            m = shelf(meas, "+")
            if m:
                parts.append(m)
            if not parts:
                return ""
            return parts[0] if len(parts) == 1 else "(" + " / ".join(parts) + ")"

        rows_txt = axis(rows_d, rows_m, sh.get("names_on") == "rows")
        cols_txt = axis(cols_d, cols_m, sh.get("names_on") == "cols")
        enc = []
        for ch, us in sh["enc"].items():
            for u in us:
                enc.append(f"<{ch} column={xa(ref(reg(u)))} />")
        if mv:
            enc.append(f"<text column={xa(tb(dsn) + '.[Multiple Values]')} />")
        flt = []
        slices = []
        if mv:
            members = "".join(f"\n              <groupfilter function='member' level='[:Measure Names]' member={xa(chr(34) + ref(n) + chr(34))} />" for n in mv_names)
            flt.append(f"          <filter class='categorical' column={xa(tb(dsn) + '.[:Measure Names]')}>\n            <groupfilter function='union' user:op='manual'>{members}\n            </groupfilter>\n          </filter>")
            slices.append(f"{tb(dsn)}.[:Measure Names]")
        for f in sh["filters"]:
            nm = reg(f["field"])
            lvl = tb(nm)
            vals = f.get("values")
            if vals is None:
                continue
            ms = "".join(f"\n                <groupfilter function='member' level={xa(lvl)} member={xa(member(v))} />" for v in vals)
            if f.get("exclude"):
                body = (f"            <groupfilter function='except' user:ui-domain='database' user:ui-enumeration='exclusive' user:ui-marker='enumerate'>\n"
                        f"              <groupfilter function='level-members' level={xa(lvl)} />\n              <groupfilter function='union'>{ms}\n              </groupfilter>\n            </groupfilter>")
                if len(vals) == 1:
                    body = (f"            <groupfilter function='except' user:ui-domain='database' user:ui-enumeration='exclusive' user:ui-marker='enumerate'>\n"
                            f"              <groupfilter function='level-members' level={xa(lvl)} />\n              <groupfilter function='member' level={xa(lvl)} member={xa(member(vals[0]))} />\n            </groupfilter>")
            elif len(vals) == 1:
                body = f"            <groupfilter function='member' level={xa(lvl)} member={xa(member(vals[0]))} user:ui-domain='database' user:ui-enumeration='inclusive' user:ui-marker='enumerate' />"
            else:
                body = f"            <groupfilter function='union' user:ui-domain='database' user:ui-enumeration='inclusive' user:ui-marker='enumerate'>{ms}\n            </groupfilter>"
            flt.append(f"          <filter class='categorical' column={xa(ref(nm))}>\n{body}\n          </filter>")
            slices.append(ref(nm))
        for local in list(deps):
            need(local)
        w(f"    <worksheet name={xa(sh['name'])}>")
        if sh.get("title"):
            w(f"      <layout-options>\n        <title>\n          <formatted-text>\n            <run>{_xesc(sh['title'])}</run>\n          </formatted-text>\n        </title>\n      </layout-options>")
        w("      <table>\n        <view>")
        used_p = sorted({m.group(1) for local in deps if local in coldefs for m in re.finditer(r"\[Parameters\]\.\[([^\]]+)\]", coldefs[local].get("formula") or "")} & set(pcols))
        w("          <datasources>" + ("\n            <datasource name='Parameters' />" if used_p else "") + f"\n            <datasource caption={xa(plan['ds'])} name={xa(dsn)} />\n          </datasources>")
        if used_p:
            w("          <datasource-dependencies datasource='Parameters'>")
            for pid in used_p:
                w(textwrap.indent(pcols[pid].strip("\n"), "      "))
            w("          </datasource-dependencies>")
        if deps:
            w(f"          <datasource-dependencies datasource={xa(dsn)}>")
            for local in sorted(deps, key=str.lower):
                if local in coldefs:
                    w(coldef(coldefs[local], "            "))
            for nm in sorted(insts, key=str.lower):
                w("            " + insts[nm])
            w("          </datasource-dependencies>")
        for x in flt:
            w(x)
        if slices:
            w("          <slices>" + "".join(f"\n            <column>{_xesc(s)}</column>" for s in slices) + "\n          </slices>")
        w("          <aggregation value='true' />\n        </view>\n        <style />")
        w("        <panes>\n          <pane selection-relaxation-option='selection-relaxation-allow'>\n            <view>\n              <breakdown value='auto' />\n            </view>")
        w(f"            <mark class={xa(sh['mark'])} />")
        if enc:
            w("            <encodings>" + "".join(f"\n              {e}" for e in enc) + "\n            </encodings>")
        w("          </pane>\n        </panes>")
        w(f"        <rows>{_xesc(rows_txt)}</rows>" if rows_txt else "        <rows />")
        w(f"        <cols>{_xesc(cols_txt)}</cols>" if cols_txt else "        <cols />")
        w("      </table>")
        w(f"      <simple-id uuid='{{{_guid(plan['name'], 'ws', sh['name']).upper()}}}' />")
        w("    </worksheet>")
    w("  </worksheets>")
    dashboards = plan["dashboards"] if with_sheets else []
    if dashboards:
        w("  <dashboards>")
        for d in dashboards:
            w(f"    <dashboard name={xa(d['name'])}>\n      <style />")
            w(f"      <size maxheight='{int(d['h'])}' maxwidth='{int(d['w'])}' minheight='{int(d['h'])}' minwidth='{int(d['w'])}' sizing-mode='fixed' />")
            w("      <zones>")
            w("        <zone h='100000' id='1' type-v2='layout-basic' w='100000' x='0' y='0' />")
            zid = 2
            for it in d["items"]:
                x, y, ww, hh = [max(0, min(100000, int(round(v * 100000)))) for v in it["box"]]
                ww, hh = max(ww, 1000), max(hh, 1000)
                pos = f"h='{hh}' id='{zid}' w='{ww}' x='{x}' y='{y}'"
                if it["kind"] == "sheet":
                    w(f"        <zone {pos} name={xa(it['ref'])} />")
                elif it["kind"] == "text":
                    runs = "".join(f"\n              <run>{_xesc(ln)}</run>" for ln in (it["ref"] or " ").split("\n"))
                    w(f"        <zone forceUpdate='true' {pos} type-v2='text'>\n          <formatted-text>{runs}\n          </formatted-text>\n        </zone>")
                else:
                    w(f"        <zone {pos} type-v2='empty' />")
                zid += 1
            w("      </zones>")
            w(f"      <simple-id uuid='{{{_guid(plan['name'], 'db', d['name']).upper()}}}' />")
            w("    </dashboard>")
        w("  </dashboards>")
    w("  <windows source-height='30'>")
    first = True
    for d in dashboards:
        w(f"    <window class='dashboard'{' maximized=' + chr(39) + 'true' + chr(39) if first else ''} name={xa(d['name'])}>\n      <viewpoints />\n      <active id='-1' />\n      <simple-id uuid='{{{_guid(plan['name'], 'wdb', d['name']).upper()}}}' />\n    </window>")
        first = False
    for sh in sheets:
        w(f"    <window class='worksheet'{' maximized=' + chr(39) + 'true' + chr(39) if first else ''} name={xa(sh['name'])}>\n      <cards>\n        <edge name='left'>\n          <strip size='160'>\n            <card type='pages' />\n            <card type='filters' />\n            <card type='marks' />\n          </strip>\n        </edge>\n        <edge name='top'>\n          <strip size='2147483647'>\n            <card type='columns' />\n          </strip>\n          <strip size='2147483647'>\n            <card type='rows' />\n          </strip>\n          <strip size='31'>\n            <card type='title' />\n          </strip>\n        </edge>\n      </cards>\n      <simple-id uuid='{{{_guid(plan['name'], 'wws', sh['name']).upper()}}}' />\n    </window>")
        first = False
    w("  </windows>")
    w("</workbook>")
    fname = re.sub(r'[\\/:*?"<>|]+', "_", plan["name"]).strip() or "workbook"
    data = {t["src"]["file"]: t["src"]["data"] for t in plan["tables"] if t["src"].get("data") is not None}
    return [{"path": f"{fname}.twb", "content": "\n".join(L) + "\n"}] + [{"path": p, "content": c} for p, c in data.items()], notes

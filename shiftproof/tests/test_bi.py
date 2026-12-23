"""Power BI <-> Tableau: formulas, the two conversions on the fixtures in tests/bi, the report and the export comparison."""
import json
import os
import sys
import xml.etree.ElementTree as ET

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import bi  # noqa: E402
import bicli  # noqa: E402
import biformula  # noqa: E402
import biread  # noqa: E402
import biwrite  # noqa: E402

FIX = os.path.join(HERE, "bi")


def load(prefix):
    out = []
    for d, _, names in os.walk(FIX):
        for n in sorted(names):
            p = os.path.join(d, n)
            rel = os.path.relpath(p, FIX).replace(os.sep, "/")
            if rel.startswith(prefix):
                out.append({"path": rel, "text": open(p, encoding="utf-8").read()})
    return out


@pytest.fixture(scope="module")
def to_pbi():
    return json.loads(bi.convert_bi(json.dumps(load("superstore.twb"))))


@pytest.fixture(scope="module")
def to_tab():
    return json.loads(bi.convert_bi(json.dumps(load("Sales")), json.dumps({"name": "Sales"})))


FIELDS = {n: {"kind": "column", "table": "Orders", "out": n, "type": t} for n, t in
          [("Sales", "real"), ("Profit", "real"), ("Region", "string"), ("Order Date", "date"), ("Customer ID", "string")]}


def t2d(formula):
    return biformula.tableau_to_dax(formula, FIELDS, "Orders")


@pytest.mark.parametrize("formula,dax", [
    ("SUM([Profit]) / SUM([Sales])", "DIVIDE(SUM('Orders'[Profit]), SUM('Orders'[Sales]))"),
    ("COUNTD([Customer ID])", "DISTINCTCOUNT('Orders'[Customer ID])"),
    ("[Sales] * (1 - 0.2)", "'Orders'[Sales] * (1 - 0.2)"),
    ('IF [Sales] > 10 THEN "a" ELSE "b" END', "IF('Orders'[Sales] > 10, \"a\", \"b\")"),
    ("DATEDIFF('day', [Order Date], TODAY())", "DATEDIFF('Orders'[Order Date], TODAY(), DAY)"),
])
def test_tableau_formulas_that_translate_on_their_own(formula, dax):
    r = t2d(formula)
    assert r["dax"] == dax
    assert r["level"] == "auto"


def test_table_calculations_are_never_half_translated():
    r = t2d("RUNNING_SUM(SUM([Sales]))")
    assert r["level"] == "manual"
    assert r["dax"] == "BLANK()"
    assert r["why"] and r["why"][0]["en"] and r["why"][0]["pt"]


def test_fixed_becomes_a_calculated_column_and_asks_for_a_check():
    r = t2d("{FIXED [Region] : SUM([Sales])}")
    assert r["level"] == "review"
    assert r["lods"] and "ALLEXCEPT" in r["lods"][0]["dax"]


COLS = {("Sales", c): {"name": c} for c in ("Amount", "Quantity", "UnitCost", "Channel", "OrderId")}


def d2t(expr, is_column=False):
    return biformula.dax_to_tableau(expr, COLS, {"Total Sales": "Total Sales"}, "Sales", is_column)


@pytest.mark.parametrize("expr,formula", [
    ("SUM(Sales[Amount])", "SUM([Amount])"),
    ("SUMX(Sales, Sales[Quantity] * Sales[UnitCost])", "SUM([Quantity] * [UnitCost])"),
    ("DISTINCTCOUNT(Sales[OrderId])", "COUNTD([OrderId])"),
])
def test_dax_formulas_that_translate_on_their_own(expr, formula):
    r = d2t(expr)
    assert r["formula"] == formula
    assert r["level"] == "auto"


def test_time_intelligence_becomes_a_table_calculation():
    r = d2t("CALCULATE([Total Sales], SAMEPERIODLASTYEAR('Calendar'[Date]))")
    assert r["level"] == "review" and r["formula"] == "LOOKUP([Total Sales], -1)"
    r = d2t("TOTALYTD([Total Sales], 'Calendar'[Date])")
    assert r["level"] == "review" and r["formula"] == "RUNNING_SUM([Total Sales])"
    r = d2t("CALCULATE([Total Sales], DATESINPERIOD('Calendar'[Date], MAX('Calendar'[Date]), -3, MONTH))")
    assert r["formula"] == "WINDOW_SUM([Total Sales], -2, 0)"
    # a moving window that is not a sum, or one Tableau has no shape for, stays with a person
    r = d2t("CALCULATE([Total Sales], DATESBETWEEN('Calendar'[Date], DATE(2024, 1, 1), DATE(2024, 6, 30)))")
    assert r["level"] == "manual" and r["formula"] == "NULL"


def test_quick_wins_both_ways():
    fields = {n: {"kind": "column", "type": t, "table": "Orders", "out": n} for n, t in (("Sales", "real"), ("Region", "string"), ("User", "string"))}
    r = biformula.tableau_to_dax("{EXCLUDE [Region]: SUM([Sales])}", fields, "Orders")
    assert r["dax"] == "CALCULATE(SUM('Orders'[Sales]), REMOVEFILTERS('Orders'[Region]))" and r["level"] == "review"
    assert biformula.tableau_to_dax("PERCENTILE([Sales], 0.9)", fields, "Orders")["dax"] == "PERCENTILE.INC('Orders'[Sales], 0.9)"
    assert biformula.tableau_to_dax("[User] = USERNAME()", fields, "Orders")["level"] == "review"
    assert d2t("USERPRINCIPALNAME()")["formula"] == "USERNAME()"


def test_total_over_all_rows_is_wrapped_so_it_mixes_with_aggregates():
    r = d2t("DIVIDE([Total Sales], CALCULATE([Total Sales], ALL(Sales)))")
    assert "MIN({FIXED : [Total Sales]})" in r["formula"]
    assert r["level"] == "review"


def test_tableau_to_power_bi_model(to_pbi):
    r = to_pbi
    assert (r["source"], r["target"]) == ("tableau", "powerbi")
    s = r["summary"]
    assert s["tables"] == 3 and s["relationships"] == 2
    assert s["auto"] + s["review"] + s["manual"] == s["total"]
    assert 0 < s["readiness"] < 100
    paths = [f["path"] for f in r["model_files"]]
    assert "superstore.SemanticModel/definition/tables/Orders.tmdl" in paths
    assert "superstore.SemanticModel/definition/relationships.tmdl" in paths
    # the free download is the model with an empty report page, so that Desktop opens it
    assert not any(p.endswith("visual.json") for p in paths)
    orders = next(f["content"] for f in r["model_files"] if f["path"].endswith("tables/Orders.tmdl"))
    assert "measure 'Profit ratio' = DIVIDE(SUM('Orders'[Profit]), SUM('Orders'[Sales]))" in orders
    assert "Sql.Database" in orders
    # a formula a person must rebuild stays blank, with the original kept next to it
    # a table calculation: its aggregate becomes a base measure; the running sum lives on the chart
    assert "measure 'Running sales (base)' = SUM('Orders'[Sales])" in orders


def test_tableau_to_power_bi_report(to_pbi):
    files = {f["path"]: f["content"] for f in to_pbi["full_files"]}
    assert "superstore.pbip" in files
    pages = json.loads(files["superstore.Report/definition/pages/pages.json"])
    assert len(pages["pageOrder"]) == 3
    visuals = [json.loads(v) for p, v in files.items() if p.endswith("visual.json")]
    types = sorted(v["visual"]["visualType"] for v in visuals)
    assert "clusteredBarChart" in types and "lineChart" in types
    for p, v in files.items():
        if p.endswith(".json") or p.endswith(".pbir") or p.endswith(".pbip"):
            json.loads(v)
    by = {v["name"]: v for v in to_pbi["visuals"]}
    assert by["Sales by region"]["level"] == "auto"
    assert by["Schedule"]["level"] == "manual"
    assert by["Running total"]["level"] == "review"
    vis = [f["content"] for f in r_full_files(to_pbi) if f["path"].endswith("visual.json") and "NativeVisualCalculation" in f["content"]]
    assert len(vis) == 1 and '"Expression": "RUNNINGSUM([Running sales (base)])"' in vis[0] and '"hidden": true' in vis[0]


def test_power_bi_project_is_whole(to_pbi):
    # Power BI Desktop: "Required artifact is missing in ... definition.pbir" when any of these is not there
    for kind in ("model_files", "full_files"):
        files = to_pbi[kind]
        assert biwrite.check_pbip(files) == []
        paths = [f["path"] for f in files]
        assert biwrite.README_NAME in paths
        for gone in paths:
            if gone.endswith((".pbir", ".pbism", "model.tmdl", "database.tmdl", "report.json", "version.json", "page.json", "pages.json", "Orders.tmdl", "CY24SU10.json")):
                assert any(gone.rsplit("/", 1)[-1] in b or gone in b or "Orders" in b for b in biwrite.check_pbip([f for f in files if f["path"] != gone])), gone
    report = next(json.loads(f["content"]) for f in to_pbi["full_files"] if f["path"].endswith("/report.json"))
    assert report["layoutOptimization"] == "None"      # required by Microsoft's report schema
    assert biwrite.check_pbip([f for f in to_pbi["full_files"] if not f["path"].endswith(".pbip")]) == ["the .pbip file is missing"]


def test_an_incomplete_power_bi_project_is_not_delivered(monkeypatch):
    monkeypatch.setattr(biwrite, "check_pbip", lambda files: ["x.Report/definition.pbir is missing"])
    with pytest.raises(ValueError, match="definition.pbir is missing"):
        bi.convert_bi(json.dumps(load("superstore.twb")))


def test_names_that_windows_would_merge_get_their_own_file():
    table = lambda n: {"name": n, "columns": [{"name": "a", "source": "[a]", "type": "string"}], "src": {"kind": "calc", "dax": "{1}"}}
    files, _ = biwrite.write_pbip({"name": "A long report name " * 8, "tables": [table("Sales/EU"), table("Sales:EU"), table("sales_eu")], "rels": [], "pages": []})
    paths = [f["path"].lower() for f in files if "/tables/" in f["path"]]
    assert len(set(paths)) == 3
    assert max(len(p) for p in paths) < 160


def test_power_bi_to_tableau_model(to_tab):
    r = to_tab
    assert (r["source"], r["target"]) == ("powerbi", "tableau")
    assert r["summary"]["tables"] == 3 and r["summary"]["relationships"] == 3
    assert [f["path"] for f in r["model_files"]] == ["Sales.twb"]
    root = ET.fromstring(r["model_files"][0]["content"])
    assert root.tag == "workbook"
    assert not root.findall("./worksheets/worksheet") or len(root.findall("./worksheets/worksheet")) <= 1
    calcs = {c.get("caption"): c.find("calculation").get("formula") for c in root.iter("column") if c.find("calculation") is not None}
    assert calcs["Total Sales"] == "SUM([Amount])"
    assert calcs["Orders"] == "COUNTD([OrderId])"
    levels = {c["name"]: c["level"] for c in r["calcs"]}
    assert levels["Sales LY"] == "review" and levels["Online Sales"] == "review" and levels["Margin"] == "auto"


def test_power_bi_to_tableau_sheets_and_dashboard(to_tab):
    root = ET.fromstring(to_tab["full_files"][0]["content"])
    sheets = [w.get("name") for w in root.findall("./worksheets/worksheet")]
    assert len(sheets) == 4
    assert len(root.findall("./dashboards/dashboard")) == 1
    areas = {(f["level"], f["area"]) for f in to_tab["findings"]}
    assert ("review", "security") in areas      # the RLS role, now a row filter field (tested below)
    assert ("manual", "model") in areas         # the inactive relationship
    assert ("review", "source") in areas        # the Power Query filter step


def test_report_opens_with_a_summary_in_both_languages(to_pbi, to_tab):
    for r in (to_pbi, to_tab):
        en, pt = r["report"]["en"], r["report"]["pt"]
        assert en.index("## Summary") < en.index("## What needs a person") < en.index("## Detail")
        assert f"{r['summary']['readiness']}% ready" in en
        assert "## Resumo" in pt and "## Summary" not in pt
        assert en.count("\n| ") == pt.count("\n| ")


def test_pbix_gets_a_clear_way_out():
    with pytest.raises(ValueError, match="pbip"):
        bi.convert_bi(json.dumps([{"path": "a.pbix", "text": ""}]))


def test_exports_of_the_same_visual_are_compared_by_value():
    a = "Region,Sales\nWest,\"1,234.50\"\nEast,200\nNorth,5\n"
    b = "Region;Sum of Sales\nwest;1.234,50\nEast;210\nSouth;7\n"
    r = json.loads(bi.compare_exports(a, b))
    assert r["ok"] and not r["same"]
    assert r["matched"] == 1 and r["different"] == 1
    assert r["n_only_a"] == 1 and r["n_only_b"] == 1
    assert r["diffs"][0]["key"] == ["East"]
    same = json.loads(bi.compare_exports(a, a.replace(",", "\t").replace("1\t234.50", "1,234.50")))
    assert same["same"]


def convert_sample(name):
    return json.loads(bi.convert_bi(json.dumps(bicli._read(os.path.join(HERE, "..", "samples", name), data=True)), json.dumps({"name": "superstore"})))


def r_full_files(r):
    return r.get("full_files") or []


def test_table_calculations_become_visual_calculations():
    fields = {n: {"kind": "column", "type": "real", "table": "Orders", "out": n} for n in ("Sales", "Profit")}
    v = biformula.tableau_to_visual("ZN(SUM([Sales])) - LOOKUP(ZN(SUM([Sales])), -1)", fields, "Orders")
    assert v["expr"] == "{{B0}} - PREVIOUS({{B0}})" and v["bases"] == ["COALESCE(SUM('Orders'[Sales]), 0)"] and v["level"] == "review"
    assert biformula.tableau_to_visual("WINDOW_AVG(SUM([Sales]), -2, 0)", fields, "Orders")["expr"] == "AVERAGEX(WINDOW(-2, REL, 0, REL, ROWS), {{B0}})"
    assert biformula.tableau_to_visual("RANK_DENSE(SUM([Profit]), 'asc')", fields, "Orders")["expr"] == "RANK(DENSE, ROWS, ORDERBY({{B0}}, ASC))"
    assert biformula.tableau_to_visual("SIZE()", fields, "Orders")["level"] == "manual"
    assert biformula.tableau_to_visual("SUM([Sales])", fields, "Orders") is None


# ---------------------------------------------------------------- parameters, row-level security, the database moving too
def _twb(extra_ds="", param_attrs=""):
    t = open(os.path.join(FIX, "superstore.twb"), encoding="utf-8").read()
    t = t.replace("value='0.15'>\n        <calculation class='tableau' formula='0.15' />",
                  "value='0.15' default-format='p0%'>\n        <calculation class='tableau' formula='0.15' />\n        <range granularity='0.05' max='0.5' min='0.' />" + param_attrs)
    i = t.find("</datasource>", t.find("federated"))
    return t[:i] + extra_ds + t[i:]


def test_tableau_parameter_with_a_range_becomes_a_what_if_parameter():
    r = json.loads(bi.convert_bi(json.dumps([{"path": "s.twb", "text": _twb()}])))
    f = next(x for x in r["model_files"] if x["path"].endswith("tables/Target margin.tmdl"))["content"]
    assert "partition 'Target margin' = calculated" in f and "source = GENERATESERIES(0, 0.5, 0.05)" in f
    assert "measure 'Target margin Value' = SELECTEDVALUE('Target margin'[Target margin], 0.15)" in f
    assert "sourceColumn: [Value]" in f and "ParameterMetadata" in f
    above = next(c for c in r["calcs"] if c["name"] == "Above target")
    assert "[Target margin Value]" in above["target"] and above["level"] == "auto"
    model = next(x for x in r["model_files"] if x["path"].endswith("model.tmdl"))["content"]
    assert "ref table 'Target margin'" in model


def test_tableau_user_filter_becomes_power_bi_roles():
    grp = """<group caption='User Filter 1' name='[User Filter 1]' name-style='unqualified' user:ui-builder='identity-set'>
        <groupfilter function='union' user:ui-domain='database' user:ui-enumeration='inclusive' user:ui-marker='enumerate'>
          <groupfilter expression='ISMEMBEROF(&quot;Sales West&quot;)' function='filter'>
            <groupfilter function='member' level='[Region]' member='&quot;West&quot;' />
          </groupfilter>
          <groupfilter expression='USERNAME() = &quot;jsmith&quot;' function='filter'>
            <groupfilter function='union'><groupfilter function='member' level='[Region]' member='&quot;East&quot;' /><groupfilter function='member' level='[Region]' member='&quot;South&quot;' /></groupfilter>
          </groupfilter>
        </groupfilter>
      </group>
    """
    r = json.loads(bi.convert_bi(json.dumps([{"path": "s.twb", "text": _twb(grp)}])))
    roles = {x["path"].rsplit("/", 1)[-1]: x["content"] for x in r["model_files"] if "/roles/" in x["path"]}
    assert "tablePermission Orders = 'Orders'[Region] = \"West\"" in roles["Sales West.tmdl"]
    assert "(USERPRINCIPALNAME() = \"jsmith\") && ('Orders'[Region] IN {\"East\", \"South\"})" in roles["User Filter 1.tmdl"]
    sec = [f for f in r["findings"] if f["area"] == "security"]
    assert sec and all(f["level"] == "review" for f in sec)


def test_power_bi_what_if_parameter_and_role_become_tableau_parameter_and_row_filter():
    files = load("Sales.")
    files.append({"path": "Sales.SemanticModel/definition/tables/Discount.tmdl", "text":
                  "table Discount\n\n\tmeasure 'Discount Value' = SELECTEDVALUE(Discount[Discount], 0.1)\n\n\tcolumn Discount\n\t\tdataType: double\n\t\tsourceColumn: [Value]\n\n"
                  "\tpartition Discount = calculated\n\t\tmode: import\n\t\tsource = GENERATESERIES(0, 0.5, 0.05)\n"})
    for f in files:
        if f["path"].endswith("Sales.tmdl"):
            f["text"] = f["text"].replace("\tmeasure Orders", "\tmeasure 'Net Sales' = [Total Sales] * (1 - [Discount Value])\n\n\tmeasure Orders")
    r = json.loads(bi.convert_bi(json.dumps(files)))
    root = ET.fromstring(r["full_files"][0]["content"])
    p = root.find("./datasources/datasource[@name='Parameters']/column")
    assert p.get("caption") == "Discount" and p.get("value") == "0.1" and p.find("range").get("granularity") == "0.05"
    calcs = {c["name"]: c for c in r["calcs"]}
    assert calcs["Discount Value"]["target"] == "[Parameters].[Parameter 1]"
    assert not any("Discount" in f["en"] and "calculated table" in f["en"] for f in r["findings"])
    rf = calcs["Row filter (Customer)"]
    assert "ISMEMBEROF(\"Region managers\") AND ([Region] = 'West')" in rf["target"] and rf["level"] == "review"


def test_custom_sql_is_converted_when_the_database_moves_too():
    r = json.loads(bi.convert_bi(json.dumps(load("superstore.twb")), json.dumps({"database": "snowflake"})))
    x = r["sql"][0]
    assert x["table"] == "Targets" and x["from"] == "tsql" and "CAST(target AS DOUBLE)" in x["target"]
    assert any(f["code"] == "bi_case" for f in x["findings"]) and x["level"] == "review"
    m = next(f for f in r["model_files"] if f["path"].endswith("tables/Targets.tmdl"))["content"]
    assert "Snowflake.Databases(\"SERVER\", \"WAREHOUSE\")" in m and "CAST(target AS DOUBLE)" in m and "#(lf)" in m
    assert not any("If the database is also changing" in f["en"] for f in r["findings"])
    with pytest.raises(ValueError):
        bi.convert_bi(json.dumps(load("superstore.twb")), json.dumps({"database": "access"}))


def test_parameter_control_on_a_dashboard_becomes_a_slicer():
    r = convert_sample("superstore.twbx")
    slicers = [json.loads(f["content"]) for f in r["full_files"] if f["path"].endswith("visual.json") and '"slicer"' in f["content"]]
    fields = [p["field"]["Column"] for v in slicers for p in v["visual"]["query"]["queryState"]["Values"]["projections"]]
    assert {"Expression": {"SourceRef": {"Entity": "Target margin"}}, "Property": "Target margin"} in fields
    assert not any("parameter control" in f["en"] for f in r["findings"])


def test_the_tableau_sample_opens_in_power_bi_with_its_numbers():
    r = convert_sample("superstore.twbx")
    files = {f["path"]: f["content"] for f in r["full_files"]}
    orders = files["superstore.SemanticModel/definition/tables/Orders.tmdl"]
    # no database and no path on somebody's machine: the rows travel in the query, and beside it as a .csv
    assert "Binary.Decompress" in orders and "Sql.Database" not in orders and '"en-US"' in orders
    assert files["data/orders.csv"].startswith("Order ID,Order Date,Customer ID,Region,Category,Sales,Profit,Quantity\n")
    assert biread._m_carried(orders)["data"] == files["data/orders.csv"]


def test_the_power_bi_sample_opens_in_tableau_with_its_numbers():
    r = convert_sample("superstore-powerbi.zip")
    files = {f["path"]: f["content"] for f in r["full_files"]}
    root = ET.fromstring(files["superstore.twb"])
    conns = [c.attrib for c in root.iter("connection") if c.attrib.get("class") == "textscan"]
    assert {c["directory"] + "/" + c["filename"] for c in conns} == {"Data/superstore/orders.csv", "Data/superstore/customers.csv", "Data/superstore/targets.csv"}
    assert all(c["directory"] + "/" + c["filename"] in files for c in conns)


def test_carried_data_keeps_the_names_the_query_gives():
    m = biwrite._m_let([biwrite._m_embedded("cust id;name\n1;x\n", "c.csv"), ("Data", "Table.PromoteHeaders(Source)"),
                        ("Renamed", 'Table.RenameColumns(Data, {{"cust id", "Customer ID"}}, MissingField.Ignore)')])
    src = biread.read_m(m, {})
    assert src["cls"] == "textscan" and src["file"].endswith("c.csv")
    assert src["data"] == '"Customer ID";name\n1;x\n'


def test_the_data_is_read_only_when_asked():
    p = os.path.join(HERE, "..", "samples", "superstore.twbx")
    assert not any(f["path"].endswith(".csv") for f in bicli._read(p))

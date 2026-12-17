"""Power BI <-> Tableau: formulas, the two conversions on the fixtures in tests/bi, the report and the export comparison."""
import json
import os
import sys
import xml.etree.ElementTree as ET

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import bi  # noqa: E402
import biformula  # noqa: E402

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
    assert ("manual", "security") in areas      # the RLS role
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

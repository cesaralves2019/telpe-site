"""SAP ABAP as a source (ABAP SQL, CDS, AMDP, BW routines, ABAP Dictionary) and as a target (ABAP SQL, CDS).

The semantic tests run the converted SQL on SQLite and compare it with SAP's documented rules written
in Python: selection ranges, FOR ALL ENTRIES, and a BW end routine that looks values up with READ TABLE.
"""
import json
import os
import random
import re
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import shiftproof  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "sap_fixtures")


def read(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        return fh.read()


def run(text, target="postgres", **opts):
    return json.loads(shiftproof.convert(text, json.dumps(dict(source="abap", target=target, **opts))))


def codes(it):
    return [f["code"] for f in it["findings"]]


def item(r, name):
    return next(i for i in r["items"] if i["name"].lower() == name.lower())


CTX = read("vbak_vbap.astabldt")


# ---------------------------------------------------------------- ABAP programs

def test_program_statements_and_rules():
    r = run(read("zsales_report.prog.abap"), sap_context=CTX, sap_client="100")
    names = [i["name"] for i in r["items"]]
    assert names[:4] == ["lt_orders", "lt_vbap", "ls_order", "lt_top"]
    orders = item(r, "lt_orders")
    # old syntax: list without commas, INTO in the middle, ranges, IS INITIAL typed by the Dictionary, client added
    assert "SELECT\n  vbeln,\n  erdat," in orders["target_sql"]
    assert "faksk = ''" in orders["target_sql"] and "vbak.mandt = '100'" in orders["target_sql"]
    assert {"abap_range", "abap_initial", "abap_client_added", "abap_into"} <= set(codes(orders))
    assert ":p_auart" in orders["target_sql"]  # a PARAMETERS value stays a parameter
    fae = item(r, "lt_vbap")
    assert "SELECT DISTINCT" in fae["target_sql"] and "FROM lt_orders AS __fae__" in fae["target_sql"]
    assert "vbap.vbeln = __fae__.vbeln" in fae["target_sql"]  # the outer column is qualified, the subquery cannot capture it
    assert "abap_fae_guarded" in codes(fae)  # the program checks IF lt_orders IS NOT INITIAL
    single = item(r, "ls_order")
    assert "LIMIT 1" in single["target_sql"] and "abap_single_ok" in codes(single)
    top = item(r, "lt_top")
    assert "h.mandt = '100'" in top["target_sql"] and "i.mandt = '100'" in top["target_sql"]
    assert "LIMIT 10" in top["target_sql"] and "TO_CHAR(CURRENT_DATE, 'YYYYMMDD')" in top["target_sql"]
    assert {"abap_division", "abap_null_initial", "abap_client"} <= set(codes(top))  # kna1 is not in the Dictionary
    logic = [i for i in r["items"] if i["kind"] == "procedure"]
    assert logic and "WRITE" in logic[0]["findings"][0]["en"]  # never dropped: listed for rewrite
    assert any(f["code"] == "abap_auth" for f in r["batch_findings"])
    out = run(read("zsales_report.prog.abap"), target="snowflake", sap_context=CTX, sap_client="100", output="sql")["files"][0]["content"]
    assert "CREATE OR REPLACE VIEW lt_orders AS" in out and "UPDATE zsales_flag" in out


def test_without_context_says_what_it_assumed():
    r = run(read("zsales_report.prog.abap"))
    orders = item(r, "lt_orders")
    assert "abap_initial_guess" in codes(orders) and "abap_client" in codes(orders)
    assert "abap_single_nokey" in codes(item(r, "ls_order"))


def test_select_options_is_a_declaration_not_sql():
    r = run("SELECT-OPTIONS s_x FOR mara-matnr.\nSELECT matnr FROM mara INTO TABLE @DATA(lt) WHERE matnr IN @s_x.")
    assert [i["name"] for i in r["items"]] == ["lt"]


def test_abap_sql_functions_and_casts():
    r = run("SELECT FROM zt FIELDS div( a, b ) AS d, concat( c1, c2 ) AS cc, length( c1 ) AS l, "
            "CAST( n AS CHAR( 10 ) ) AS t, dats_add_days( d1, 5, 'FAIL' ) AS d2 INTO TABLE @DATA(lt).", target="spark")
    sql = item(r, "lt")["target_sql"]
    assert "SIGN(a) * SIGN(b) * ( ABS(a) DIV ABS(b) )" in " ".join(sql.split())  # truncation toward zero for any sign
    assert "c1 || c2" in sql or "CONCAT(c1, c2)" in sql
    assert "LENGTH(RTRIM(c1))" in sql
    assert "CAST(n AS VARCHAR(10))" in sql
    assert "DATE_FORMAT(DATE_ADD(TO_DATE(d1, 'yyyyMMdd'), 5), 'yyyyMMdd')" in sql


# ---------------------------------------------------------------- semantics on a real engine

def _sap_range(value, rng):
    """SAP's documented rule for value IN range_table."""
    import fnmatch

    def match(row):
        o, lo, hi = row["option"], row["low"], row["high"]
        if o == "EQ":
            return value == lo
        if o == "NE":
            return value != lo
        if o == "GT":
            return value > lo
        if o == "GE":
            return value >= lo
        if o == "LT":
            return value < lo
        if o == "LE":
            return value <= lo
        if o == "BT":
            return lo <= value <= hi
        if o == "NB":
            return not (lo <= value <= hi)
        if o in ("CP", "NP"):
            pat = lo.replace("[", "[[]").replace("+", "?")
            ok = fnmatch.fnmatchcase(value, pat)
            return ok if o == "CP" else not ok
        raise AssertionError(o)
    inc = [x for x in rng if x["sign"] == "I"]
    exc = [x for x in rng if x["sign"] == "E"]
    return (not inc or any(match(x) for x in inc)) and not any(match(x) for x in exc)


def test_selection_range_semantics_match_sap_on_sqlite():
    r = run("SELECT matnr FROM mara INTO TABLE @DATA(lt) WHERE matnr IN @s_matnr.", target="sqlite")
    sql = item(r, "lt")["target_sql"]
    rnd = random.Random(7)
    values = ["A1", "A2", "B1", "B7", "C3", "AB", "Z9", "A_1", "A%2"]
    options = ["EQ", "NE", "GT", "GE", "LT", "LE", "BT", "NB", "CP", "NP"]
    for trial in range(60):
        db = sqlite3.connect(":memory:")
        db.execute("PRAGMA case_sensitive_like = ON")
        db.execute("CREATE TABLE mara (matnr TEXT)")
        db.executemany("INSERT INTO mara VALUES (?)", [(v,) for v in values])
        db.execute('CREATE TABLE s_matnr (sign TEXT, "option" TEXT, low TEXT, high TEXT)')
        rng = []
        for _ in range(rnd.randint(0, 3)):
            o = rnd.choice(options)
            lo = rnd.choice(values) if o not in ("CP", "NP") else rnd.choice(["A*", "*1", "B+", "A_*", "*%*", "Z*"])
            hi = max(lo, rnd.choice(values)) if o in ("BT", "NB") else ""
            rng.append({"sign": rnd.choice("IIE"), "option": o, "low": lo, "high": hi})
        db.executemany("INSERT INTO s_matnr VALUES (?, ?, ?, ?)", [(x["sign"], x["option"], x["low"], x["high"]) for x in rng])
        got = sorted(v for (v,) in db.execute(sql))
        want = sorted(v for v in values if _sap_range(v, rng))
        assert got == want, (rng, got, want)


def test_for_all_entries_semantics_on_sqlite():
    r = run("SELECT carrid, connid FROM sflight FOR ALL ENTRIES IN @lt_keys WHERE carrid = @lt_keys-carrid AND seatsocc > @lt_keys-minimum "
            "INTO TABLE @DATA(lt_out).", target="sqlite")
    sql = item(r, "lt_out")["target_sql"]
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE sflight (carrid TEXT, connid INT, seatsocc INT)")
    flights = [("LH", 400, 10), ("LH", 400, 50), ("LH", 401, 90), ("AA", 17, 5), ("UA", 9, 70)]
    db.executemany("INSERT INTO sflight VALUES (?, ?, ?)", flights)
    db.execute("CREATE TABLE lt_keys (carrid TEXT, minimum INT)")
    keys = [("LH", 0), ("LH", 20), ("UA", 100)]
    db.executemany("INSERT INTO lt_keys VALUES (?, ?)", keys)
    got = sorted(db.execute(sql).fetchall())
    # SAP: union of the result for each row of the internal table, duplicate rows removed
    want = sorted({(c, n) for k, m in keys for c, n, s in flights if c == k and s > m})
    assert got == want


def test_bw_end_routine_loop_matches_abap_on_sqlite():
    r = run(read("bw_transformation.abap"), target="sqlite")
    loop = next(i for i in r["items"] if i["name"].startswith("result_package_loop"))
    assert "itab_loop" in codes(loop) and "itab_lookup" in codes(loop)
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE result_package (material TEXT, matl_group TEXT, calday TEXT, calmonth TEXT, quantity INT, price INT, amount INT)")
    rows = [("M1", "", "20240315", "", 2, 5, 0), ("M2", "OLD", "20231201", "", 1, 7, 0), ("M9", "", "20240101", "", 3, 3, 0)]
    db.executemany("INSERT INTO result_package VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    db.execute("CREATE TABLE lt_mat (material TEXT, matl_group TEXT)")
    db.executemany("INSERT INTO lt_mat VALUES (?, ?)", [("M1", "G1"), ("M2", "G2")])
    db.execute(loop["target_sql"])
    got = sorted(db.execute("SELECT material, matl_group, calmonth, amount FROM result_package").fetchall())
    # what the ABAP loop does, row by row
    lookup = {"M1": "G1", "M2": "G2"}
    want = sorted((m, lookup.get(m, "UNKNOWN"), cd[:6], q * p) for m, _, cd, _, q, p, _ in rows)
    assert got == want
    delete = next(i for i in r["items"] if i["name"].startswith("source_package_delete"))
    assert 'DELETE FROM source_package' in delete["target_sql"] and "UPPER(doc_type) LIKE 'Z%'" in delete["target_sql"]
    field = item(r, "compute_0doc_key")
    assert "RTRIM(source_fields.doc_number) || '-' || RTRIM(source_fields.doc_item) AS result" in field["target_sql"]
    assert any(f["code"] == "abap_sort" for f in r["batch_findings"])
    fae = item(r, "lt_mat")
    assert '"/BI0/PMATERIAL"' in fae["target_sql"] and "abap_bw_names" in codes(fae)


def test_untranslatable_loop_is_listed_not_dropped():
    src = """DATA lt TYPE STANDARD TABLE OF zt.
LOOP AT lt ASSIGNING FIELD-SYMBOL(<l>).
  CALL FUNCTION 'Z_SOMETHING' EXPORTING iv = <l>-a.
ENDLOOP."""
    r = run(src)
    proc = [i for i in r["items"] if i["kind"] == "procedure"]
    assert proc and "CALL" in proc[0]["findings"][0]["en"] and "LOOP" in proc[0]["findings"][0]["en"]


# ---------------------------------------------------------------- CDS

def test_cds_view_associations_and_analytical_query():
    r = run(read("sales.asddls"), target="snowflake", sap_context=CTX, sap_client="100")
    v = item(r, "Z_I_SalesItem")
    sql = v["target_sql"]
    assert "LEFT OUTER JOIN kna1 AS _Customer" in sql and "ON h.kunnr = _Customer.kunnr" in sql
    assert "_Text_f2.spras = :sy-langu" in sql  # path filter and session language
    assert "CAST(i.netwr AS DECIMAL(15, 2)) AS NetAmount" in sql
    assert "DATEDIFF(DAY," in sql
    assert {"cds_assoc", "cds_assoc_many", "cds_exposed", "cds_params", "abap_client_added"} <= set(codes(v))
    q = item(r, "Z_Q_Sales")
    qs = q["target_sql"]
    assert "SUM(NetAmount) AS NetAmount" in qs and "SUM(CASE WHEN Currency = 'EUR' THEN NetAmount END) AS NetEur" in qs
    assert re.search(r"SUM\(AgeDays\)\s*\)\s*/\s*\(\s*SUM\(NetAmount\)", qs)  # formula on aggregated values
    assert "GROUP BY\n  SoldTo" in qs
    assert {"cds_query", "cds_query_free"} <= set(codes(q))
    cube = item(r, "Z_C_SalesCube")
    assert "FROM Z_I_SalesItem" in cube["target_sql"] and "cds_call_params" in codes(cube)
    assert "abap_client" not in codes(cube)  # a CDS view of the input is not a database table


# ---------------------------------------------------------------- AMDP

def test_amdp_table_variables_become_ordered_views():
    r = run(read("zcl_sales_amdp.clas.abap"), target="databricks", sap_client="100")
    heads, items = item(r, "get_open_items_lt_heads"), item(r, "get_open_items_et_items")
    assert "mandt = '100'" in heads["target_sql"]
    assert "FROM get_open_items_lt_heads AS h" in items["target_sql"]
    assert "COALESCE(i.netwr, 0)" in items["target_sql"] and "CASE WHEN i.kwmeng = 0 THEN 0" in items["target_sql"]
    assert r["order"].index("get_open_items_lt_heads") < r["order"].index("get_open_items_et_items")


# ---------------------------------------------------------------- Dictionary

def test_abapgit_dictionary_files_type_the_table():
    ctx = read("vbak.tabl.xml") + "\n" + read("zorder_id.dtel.xml")
    r = run("SELECT order_id FROM zorders INTO TABLE @DATA(lt) WHERE status IS INITIAL AND amount > 0.", sap_context=ctx, sap_client="200")
    it = item(r, "lt")
    assert "status = '00'" in it["target_sql"]  # NUMC(2): initial value is zeros
    assert "zorders.mandt = '200'" in it["target_sql"]
    r2 = run(read("vbak_vbap.astabldt"), target="snowflake")
    t = item(r2, "vbak")
    assert t["kind"] == "ddl" and "netwr" in t["target_sql"].lower()
    assert {"ddic_table", "ddic_curr", "ddic_dats"} <= set(codes(t))


def test_dd03l_export_context():
    csv = "TABNAME\tFIELDNAME\tKEYFLAG\tDATATYPE\tLENG\tDECIMALS\nZT\tMANDT\tX\tCLNT\t3\t0\nZT\tID\tX\tINT4\t10\t0\nZT\tDT\t\tDATS\t8\t0\n"
    r = run("SELECT SINGLE * FROM zt INTO @DATA(ls) WHERE id = 1. SELECT * FROM zt INTO TABLE @DATA(lt) WHERE dt IS INITIAL ORDER BY PRIMARY KEY.", sap_context=csv)
    assert "abap_single_ok" in codes(item(r, "ls"))
    lt = item(r, "lt")
    assert "dt = '00000000'" in lt["target_sql"] and "ORDER BY\n  id" in lt["target_sql"]
    assert "abap_client_param" in codes(lt)  # no client given: a :client parameter


# ---------------------------------------------------------------- whole projects

def test_project_with_abapgit_files():
    files = [{"path": "src/zsales_report.prog.abap", "text": read("zsales_report.prog.abap")},
             {"path": "src/sales.ddls.asddls", "text": read("sales.asddls")},
             {"path": "src/vbak.tabl.xml", "text": read("vbak.tabl.xml")}]
    r = json.loads(shiftproof.convert_project(json.dumps(files), json.dumps({"source": "abap", "target": "postgres"})))
    paths = [f["path"] for f in r["files"]]
    assert "converted/src/zsales_report.prog.sql" in paths and "converted/src/sales.ddls.sql" in paths
    names = {i["name"] for i in r["items"]}
    assert {"lt_orders", "Z_I_SalesItem", "Z_Q_Sales"} <= names
    assert r["summary"]["files"] == 2


# ---------------------------------------------------------------- SAP ABAP as the target

def test_sql_to_cds_and_abap_sql():
    text = read("postgres_to_abap.sql")
    r = json.loads(shiftproof.convert(text, json.dumps({"source": "postgres", "target": "abap", "output": "cds"})))
    t = item(r, "sales.orders")
    assert "define table zorders {" in t["target_sql"] and "key mandt : mandt not null;" in t["target_sql"]
    v = item(r, "sales.big_customers")
    assert v["target_sql"].startswith("@AccessControl.authorizationCheck: #NOT_REQUIRED")
    assert "define view entity ZBIG_CUSTOMERS" in v["target_sql"] and "from zorders as o" in v["target_sql"]
    assert "dats_add_days( $session.system_date, -30, 'FAIL' )" in v["target_sql"]
    assert "division( SUM( o.amount ), COUNT(*), 10 )" in v["target_sql"]
    assert "( c.country = 'IE' or c.country = 'PT' )" in v["target_sql"]
    ranked = item(r, "sales.ranked")
    assert "abapt_no_cds" in codes(ranked)
    assert ranked["target_sql"] == "SELECT FROM ZBIG_CUSTOMERS FIELDS customer_id, total, ROW_NUMBER( ) OVER( ORDER BY total DESCENDING ) AS rn INTO TABLE @DATA(ranked)."
    last = r["items"][-1]
    assert "FROM @ranked AS r INNER JOIN customers AS c ON c~id = r~customer_id" in last["target_sql"]
    assert "UP TO 10 ROWS." in last["target_sql"]
    paths = [f["path"] for f in r["files"]]
    assert paths == ["src/zorders.tabl.astabldt", "src/zbig_customers.ddls.asddls", "src/zcl_shiftproof_queries.clas.abap"]
    prog = json.loads(shiftproof.convert(text, json.dumps({"source": "postgres", "target": "abap", "output": "abap"})))["files"][0]
    assert prog["path"] == "zshiftproof_queries.prog.abap" and "REPORT zshiftproof_queries." in prog["content"]


def test_abap_round_trip_both_directions():
    """ABAP -> Snowflake -> ABAP keeps the query."""
    r = run("SELECT FROM vbak FIELDS vbeln, netwr WHERE auart = 'TA' INTO TABLE @DATA(lt).", target="snowflake")
    back = json.loads(shiftproof.convert(item(r, "lt")["target_sql"] + ";", json.dumps({"source": "snowflake", "target": "abap", "output": "abap"})))
    assert "SELECT FROM vbak FIELDS vbeln, netwr WHERE auart = 'TA'" in back["items"][0]["target_sql"]

// Shiftproof converter page.
import * as ws from "./workspace-ui.js?b=20261222d";
import { writeZip } from "./zip.js?b=20261222d";
import { TARGETS as DIALECTS, SOURCES, outputsFor, showLevel } from "./routes.js?b=20261222d";
const FREE_LIMIT = 3;
const BUILD = "20261222d";
const $ = (s) => document.querySelector(s);
// "Wrong conversion?": a GitHub issue filled with the route, the statement, the output and the findings
function wrongUrl(it) {
  const cut = (x, n) => (x || "").length > n ? x.slice(0, n) + "\n-- (cut)" : (x || "");
  const fence = "```";
  const body = [`Route: ${last.source} -> ${last.target} · engine ${last.engine} · sqlglot ${last.sqlglot}`, "",
    "Source:", fence + "sql", cut(it.source, 2500), fence, "", "Shiftproof wrote:", fence + "sql", cut(it.target_sql, 2500), fence, "",
    "Findings: " + (it.findings.map((f) => f.code).join(", ") || "none"), "", "What is wrong, and what you expected:", ""].join("\n");
  const q = new URLSearchParams({ title: `Conversion ${last.source} -> ${last.target}: `, labels: "conversion", body });
  return window.SP.FEEDBACK + "?" + q.toString();
}
const t = (k, v) => window.SP.t(k, v);

const PRESETS = [
  ["athena", "spark", "glue"], ["snowflake", "databricks", "databricks"], ["pyspark", "athena", "sql"],
  ["teradata", "snowflake", "assessment"], ["cobol", "oracle", "cobol"], ["oracle", "postgres", "assessment"],
  ["abap", "snowflake", "sql"], ["tsql", "pyspark", "dataframe"],
];
// table definitions for the ABAP example (SAP context): client, keys and types make the conversion exact
const SAP_CONTEXT_SAMPLE = `define table vbak {
  key mandt : mandt not null;
  key vbeln : vbeln_va not null;
  erdat : erdat;
  auart : auart;
  vkorg : vkorg;
  netwr : netwr_ap;
  waerk : waers;
  kunnr : kunnr;
  faksk : abap.char(2);
}
define table vbap {
  key mandt : mandt not null;
  key vbeln : vbeln_va not null;
  key posnr : posnr_va not null;
  matnr : matnr;
  kwmeng : kwmeng;
  netwr : netwr_ap;
}`;

const SAMPLES = {
  abap: `REPORT zsales_report.

TABLES: vbak.
SELECT-OPTIONS: s_vkorg FOR vbak-vkorg,
                s_erdat FOR vbak-erdat.
PARAMETERS: p_auart TYPE vbak-auart DEFAULT 'TA'.

DATA lt_orders TYPE STANDARD TABLE OF vbak.

START-OF-SELECTION.
  " Orders of the period: selection ranges, IS INITIAL, implicit client
  SELECT vbeln erdat vkorg netwr waerk
    FROM vbak
    INTO CORRESPONDING FIELDS OF TABLE lt_orders
    WHERE vkorg IN s_vkorg
      AND erdat IN s_erdat
      AND auart EQ p_auart
      AND faksk IS INITIAL.

  " Items of those orders
  IF lt_orders IS NOT INITIAL.
    SELECT vbeln, posnr, matnr, kwmeng, netwr
      FROM vbap
      FOR ALL ENTRIES IN @lt_orders
      WHERE vbeln = @lt_orders-vbeln
      INTO TABLE @DATA(lt_items).
  ENDIF.

  " Top customers
  SELECT FROM vbak AS h
    INNER JOIN vbap AS i ON h~vbeln = i~vbeln
    LEFT OUTER JOIN kna1 AS k ON k~kunnr = h~kunnr
    FIELDS h~kunnr, k~name1, SUM( i~netwr ) AS total,
           division( SUM( i~kwmeng ), COUNT(*), 2 ) AS avg_qty
    WHERE h~erdat <= @sy-datum
    GROUP BY h~kunnr, k~name1
    ORDER BY total DESCENDING
    INTO TABLE @DATA(lt_top)
    UP TO 10 ROWS.

*@@shiftproof-file Z_I_SALESITEM.asddls
@AccessControl.authorizationCheck: #CHECK
@EndUserText.label: 'Sales order items'
define view entity Z_I_SalesItem
  as select from vbap as i
    inner join vbak as h on h.vbeln = i.vbeln
  association [0..1] to kna1 as _Customer on $projection.SoldTo = _Customer.kunnr
{
  key i.vbeln as SalesOrder,
  key i.posnr as Item,
      h.kunnr as SoldTo,
      _Customer.name1 as CustomerName,
      cast( i.netwr as abap.dec( 15, 2 ) ) as NetAmount,
      dats_days_between( h.erdat, $session.system_date ) as AgeDays,
      case when i.matnr = '' then 'SERVICE' else 'MATERIAL' end as ItemType
}
where h.auart = 'TA'
`,
  presto: `-- Example: three Athena views that depend on each other
CREATE OR REPLACE VIEW "AwsDataCatalog"."sales"."orders_clean" AS
SELECT
  order_id,
  customer_id,
  date_parse(created_at, '%Y-%m-%d %H:%i:%s') AS created_ts,
  CAST(amount_cents AS integer) / 100 AS amount,
  json_extract_scalar(payload, '$.channel') AS channel,
  url_extract_host(referrer) AS referrer_host,
  tags[1] AS first_tag
FROM sales.raw_orders
WHERE regexp_like(order_id, '^ORD-[0-9]+$');

CREATE OR REPLACE VIEW sales.customer_daily AS
SELECT
  customer_id,
  date_trunc('day', created_ts) AS day,
  count(*) AS orders,
  sum(amount) / count(*) AS avg_amount,
  array_agg(order_id ORDER BY created_ts) AS order_ids,
  map_agg(channel, amount) AS amount_by_channel
FROM sales.orders_clean
GROUP BY 1, 2;

CREATE OR REPLACE VIEW sales.top_customers AS
SELECT customer_id, sum(orders) AS orders, approx_percentile(avg_amount, 0.5) AS median_ticket
FROM sales.customer_daily
WHERE day >= current_date - interval '30' day
GROUP BY customer_id
ORDER BY orders DESC
LIMIT 100;
`,
  spark: `-- Example: Spark SQL views
CREATE OR REPLACE VIEW sales.orders_clean AS
SELECT
  order_id,
  customer_id,
  to_timestamp(created_at, 'yyyy-MM-dd HH:mm:ss') AS created_ts,
  CAST(amount_cents AS INT) / 100 AS amount,
  get_json_object(payload, '$.channel') AS channel,
  tags[0] AS first_tag
FROM sales.raw_orders
WHERE order_id RLIKE '^ORD-[0-9]+$';

CREATE OR REPLACE VIEW sales.customer_daily AS
SELECT
  customer_id,
  date_trunc('DAY', created_ts) AS day,
  count(*) AS orders,
  collect_set(channel) AS channels,
  percentile_approx(amount, 0.5) AS median_amount
FROM sales.orders_clean
GROUP BY customer_id, date_trunc('DAY', created_ts)
ORDER BY orders DESC;
`,
  pyspark: `# Example: an AWS Glue job that builds tables with spark.sql
import sys
from awsglue.context import GlueContext
from awsglue.utils import getResolvedOptions
from pyspark.context import SparkContext

args = getResolvedOptions(sys.argv, ["JOB_NAME", "RUN_DATE"])
glue_context = GlueContext(SparkContext())
spark = glue_context.spark_session
run_date = args["RUN_DATE"]

orders = spark.sql(f"""
    SELECT order_id, customer_id, CAST(amount_cents AS INT) / 100 AS amount,
           get_json_object(payload, '$.channel') AS channel
    FROM sales.raw_orders
    WHERE dt = '{run_date}'
""")
orders.createOrReplaceTempView("orders_clean")

daily = spark.sql("""
    SELECT customer_id, count(*) AS orders, collect_list(channel) AS channels
    FROM orders_clean
    GROUP BY customer_id
""")
top = daily.filter("orders > 5").orderBy("orders", ascending=False)
top.write.mode("overwrite").saveAsTable("analytics.top_customers")
`,
  snowflake: `-- Example: Snowflake view
CREATE OR REPLACE VIEW analytics.public.customer_orders AS
SELECT
  customer_id,
  IFF(status = 'paid', amount, 0) AS paid_amount,
  TRY_TO_NUMBER(raw_qty) AS qty,
  ARRAY_AGG(order_id) WITHIN GROUP (ORDER BY created_at DESC) AS recent_orders,
  DATEADD(day, 30, MIN(created_at)) AS renewal_date
FROM raw.public.orders
GROUP BY customer_id, status, amount, raw_qty;
`,
  bigquery: `-- Example: BigQuery view
CREATE OR REPLACE VIEW shop.daily_sales AS
SELECT
  FORMAT_DATE('%Y-%m', DATE(created_at)) AS month,
  SAFE_CAST(qty AS INT64) AS qty,
  SAFE_DIVIDE(revenue, orders) AS avg_ticket,
  ARRAY_AGG(sku ORDER BY created_at) AS skus
FROM shop.orders
GROUP BY 1, 2, 3;
`,
  tsql: `-- Example: SQL Server view
CREATE VIEW dbo.recent_customers AS
SELECT TOP 100
  c.id,
  ISNULL(c.nickname, c.name) AS display_name,
  DATEADD(day, -30, GETDATE()) AS since,
  LEN(c.email) AS email_len
FROM dbo.customers c
WHERE c.created_at > DATEADD(day, -30, GETDATE())
ORDER BY c.created_at DESC;
`,
  teradata: `-- Example: a Teradata BTEQ script
.LOGON tdprod/etl_user,;
CREATE VIEW risk.recent_tx AS
SEL t.acct_id, t.amount, t.tx_date,
    ZEROIFNULL(t.fee) AS fee
FROM risk.transactions t
WHERE t.tx_date > CURRENT_DATE - 30
QUALIFY ROW_NUMBER() OVER (PARTITION BY t.acct_id ORDER BY t.tx_date DESC) <= 5;
.IF ERRORCODE <> 0 THEN .QUIT 8;
COLLECT STATISTICS ON risk.transactions COLUMN (acct_id);
.QUIT 0;
`,
  db2: `-- Example: IBM Db2 views and queries
CREATE VIEW LOANS.OVERDUE AS
SELECT L.LOAN_ID, VALUE(L.PAID, 0) AS PAID,
       DECIMAL(L.BALANCE * 1.05, 15, 2) AS WITH_FEE,
       CURRENT DATE - 90 DAYS AS CUTOFF
  FROM LOANS.LOAN L
 WHERE L.DUE_DATE < CURRENT DATE - 90 DAYS;

SELECT CURRENT TIMESTAMP FROM SYSIBM.SYSDUMMY1;

SELECT LOAN_ID FROM LOANS.OVERDUE FETCH FIRST 10 ROWS ONLY WITH UR;
`,
  cobol: `000100 IDENTIFICATION DIVISION.
000200 PROGRAM-ID. ACCTRPT.
000300 DATA DIVISION.
000400 WORKING-STORAGE SECTION.
000500     EXEC SQL INCLUDE SQLCA END-EXEC.
000600 01  WS-ACCT-ID          PIC X(10).
000700 01  WS-BALANCE          PIC S9(13)V99 COMP-3.
000800 01  WS-BRANCH           PIC X(4).
000900 PROCEDURE DIVISION.
001000*    ACCOUNTS OPENED IN THE LAST 30 DAYS
001100     EXEC SQL
001200         DECLARE C-ACCT CURSOR WITH HOLD FOR
001300         SELECT ACCT_ID, VALUE(BALANCE, 0), CHAR(OPEN_DATE)
001400           FROM BANK.ACCOUNTS
001500          WHERE BRANCH_ID = :WS-BRANCH
001600            AND OPEN_DATE > CURRENT DATE - 30 DAYS
001700          FOR READ ONLY
001800     END-EXEC.
001900     EXEC SQL OPEN C-ACCT END-EXEC.
002000     EXEC SQL
002100         SELECT DECIMAL(SUM(BALANCE), 15, 2)
002200           INTO :WS-BALANCE
002300           FROM BANK.ACCOUNTS
002400          WHERE BRANCH_ID = :WS-BRANCH
002500          WITH UR
002600     END-EXEC.
002700     IF SQLCODE = 100
002800        DISPLAY 'NO ROWS'.
002900     EXEC SQL CLOSE C-ACCT END-EXEC.
003000     STOP RUN.
`,
  oracle: `-- Example: Oracle, a view and a stored procedure
CREATE OR REPLACE VIEW hr.staff AS
SELECT employee_id, NVL(commission_pct, 0) AS commission,
       DECODE(status, 'A', 'active', 'inactive') AS status_label
FROM hr.employees;

CREATE OR REPLACE PROCEDURE hr.raise_salary(p_id NUMBER, p_pct NUMBER) IS
  v_salary NUMBER;
BEGIN
  SELECT salary INTO v_salary FROM hr.employees WHERE employee_id = p_id;
  IF v_salary IS NOT NULL THEN
    UPDATE hr.employees SET salary = salary * (1 + p_pct / 100) WHERE employee_id = p_id;
  END IF;
END;
/
`,
  generic: `-- Example
CREATE VIEW analytics.customer_totals AS
SELECT
  customer_id,
  COUNT(*) AS orders,
  SUM(amount) / COUNT(*) AS avg_amount,
  MAX(created_at) AS last_order
FROM sales.orders
WHERE status = 'paid'
GROUP BY customer_id
ORDER BY orders DESC;
`,
};
function sampleFor(src) {
  if (["athena", "presto", "trino"].includes(src)) return SAMPLES.presto;
  if (["spark", "databricks", "hive"].includes(src)) return SAMPLES.spark;
  return SAMPLES[src] || SAMPLES.generic;
}

// ------------------------------------------------------------------ engine
let worker = null, seq = 0, booted = false;
const pending = new Map();
function engine() {
  if (!worker) {
    worker = new Worker(new URL("./worker.js?b=" + BUILD, import.meta.url), { type: "module" });
    worker.onmessage = (e) => { const p = pending.get(e.data.id); if (p) { pending.delete(e.data.id); p(e.data); } };
    worker.onerror = (e) => { for (const [id, p] of pending) { pending.delete(id); p({ ok: false, error: e.message || "worker error" }); } };
  }
  return worker;
}
function call(msg) {
  return new Promise((resolve) => { const id = ++seq; pending.set(id, resolve); engine().postMessage({ id, ...msg }); });
}

// ------------------------------------------------------------------ state
let last = null, lastMd = null, lastFile = null;
let tab = "report";

function status(text, err) { const s = $("#status"); s.textContent = text; s.classList.toggle("err", !!err); }
function toast(text, ms) { const el = $("#toast"); el.textContent = text; el.classList.add("on"); setTimeout(() => el.classList.remove("on"), ms || 1400); }
function esc(s) { return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
// one converted statement as it is pasted: SQL ends with ";", ABAP SQL already ends with "." and CDS has no terminator
function stmt(it) { return last && last.target === "abap" ? it.target_sql : it.target_sql + ";"; }
function rich(s) { return esc(s).replace(/`([^`]+)`/g, "<code>$1</code>"); }

function fillOutputs() {
  const target = $("#to").value, sel = $("#output"), prev = sel.value || localStorage.getItem("sp.output");
  const outs = outputsFor(target, $("#from").value);
  sel.innerHTML = outs.map((o) => `<option value="${o}">${esc(t("out." + o))}</option>`).join("");
  sel.value = outs.includes(prev) ? prev : outs[0];
  syncJobOpts();
  showLevel($("#level"), $("#from").value, $("#to").value);
}
function syncJobOpts() {
  const job = ["glue", "pyspark", "dataframe", "dataframe_glue"].includes($("#output").value);
  document.querySelectorAll(".job-opt").forEach((el) => { el.hidden = !job; });
  $("#sapopts").hidden = $("#from").value !== "abap";
}
function options() {
  return { source: $("#from").value, target: $("#to").value, output: $("#output").value,
           mode: $("#mode").value, target_db: $("#db").value, s3_path: $("#s3").value,
           limit: ws.account.state().pro ? 0 : FREE_LIMIT,
           lang: window.SP.lang, filename: lastFile || "program.cbl",
           sap_context: $("#from").value === "abap" ? $("#sapctx").value : "", sap_client: $("#sapclient").value.trim() };
}
function remember() {
  localStorage.setItem("sp.from", $("#from").value);
  localStorage.setItem("sp.to", $("#to").value);
  localStorage.setItem("sp.output", $("#output").value);
  const u = new URL(location.href);
  u.searchParams.set("from", $("#from").value); u.searchParams.set("to", $("#to").value);
  history.replaceState(null, "", u);
  document.title = `${SOURCES[$("#from").value]} → ${DIALECTS[$("#to").value]} · Shiftproof`;
}

async function run() {
  const sql = $("#sql").value;
  localStorage.setItem("sp.sql", sql);
  remember();
  if (!sql.trim()) { last = null; render(); return; }
  const btn = $("#convert");
  btn.disabled = true;
  status(booted ? t("app.working") : t("app.loading"));
  const r = await call({ type: "convert", sql, options: options() });
  btn.disabled = false;
  if (!r.ok) { status(t("app.failed") + r.error, true); return; }
  booted = true;
  last = r.result;
  lastMd = r.md || null;
  // history: only when the user created and unlocked a workspace; encrypted, stays in this browser
  ws.account.addRun({ from: $("#from").value, to: $("#to").value, output: last.output, sql,
    fromName: SOURCES[$("#from").value], toName: DIALECTS[$("#to").value], n: last.items.length, counts: last.counts }).catch(() => {});
  status(t("app.done", { n: last.items.length, ms: r.ms }));
  render();
}

// ------------------------------------------------------------------ render
function render() {
  const out = $("#out");
  document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
  if (!last || (!last.items.length && !last.batch_findings.length)) { out.innerHTML = `<div class="empty">${esc(t("app.empty"))}</div>`; return; }
  const lang = window.SP.lang;
  const lvl = (f) => `<div class="finding"><span class="lvl ${f.level}">${esc(t("app.lvl." + f.level))}</span><div>${rich(f[lang])}</div></div>`;
  let html = "";
  if (last.truncated) html += `<div class="limit">${t("app.limit", { n: last.items.length, total: last.total_statements })} <button class="linkish" id="open-ws">${esc(t("app.haveLicense"))}</button></div>`;
  const c = last.counts;
  html += `<div class="chips">${["error", "warning", "fixed", "info"].filter((k) => c[k]).map((k) => `<span class="chip ${k}">${esc(t("app.cnt." + k, { n: c[k] }))}</span>`).join("")}${lastMd ? `<button class="btn ghost small" id="copy-md">${esc(t("app.copyMd"))}</button>` : ""}</div>`;

  if (tab === "report") {
    const notes = (last.route_note ? [last.route_note] : []).concat(last.batch_findings);
    if (notes.length) html += `<div class="view-card">${notes.map(lvl).join("")}</div>`;
    if (last.order.length > 1) html += `<p class="status">${esc(t("app.order", { list: last.order.join(" → ") }))}</p>`;
    const order = { error: 0, warning: 1, fixed: 2, info: 3 };
    for (const it of last.items) {
      const deps = last.deps[it.name] || [];
      html += `<div class="view-card"><header><b>${esc(it.name)}</b><span class="meta">${esc(t("app.line", { n: it.line }))}${deps.length ? " · " + esc(t("app.dependsOn", { list: deps.join(", ") })) : ""}</span></header>`;
      const fs = [...it.findings].sort((a, b) => order[a.level] - order[b.level]);
      html += fs.length ? fs.map(lvl).join("") : `<div class="finding none">${esc(t(it.status === "unverified" ? "app.unverified" : "app.noFindings"))}</div>`;
      html += `<a class="linkish wrong" href="${esc(wrongUrl(it))}" target="_blank" rel="noopener" title="${esc(t("app.wrongTip"))}">${esc(t("app.wrong"))}</a>`;
      html += `</div>`;
    }
  } else if (tab === "sql") {
    last.items.forEach((it, i) => {
      if (["error", "procedure", "command"].includes(it.kind)) return;
      html += `<div class="out-head"><b>${esc(it.name)}</b><button class="btn ghost small" data-copy="sql:${i}">${esc(t("app.copy"))}</button></div><pre class="out">${esc(stmt(it))}</pre>`;
    });
  } else {
    const files = last.files || [];
    if (!files.length) html += `<div class="empty">${esc(t("app.empty"))}</div>`;
    else html += `<div class="out-head"><b>${esc(t("out." + last.output))}</b><button class="btn primary small" id="dl">${esc(files.length > 1 ? t("app.downloadZip") : t("app.download"))}</button></div>`;
    files.forEach((f, i) => {
      html += `<div class="out-head"><b>${esc(f.path)}</b><button class="btn ghost small" data-copy="file:${i}">${esc(t("app.copy"))}</button></div><pre class="out">${esc(f.content)}</pre>`;
    });
  }
  out.innerHTML = html;
}

async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast(t("app.copied")); }
  catch { const ta = document.createElement("textarea"); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); toast(t("app.copied")); }
}
function saveBlob(name, blob) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}

function downloadFiles() {
  const files = last.files || [];
  if (files.length === 1) saveBlob(files[0].path.split("/").pop(), new Blob([files[0].content], { type: "text/plain" }));
  else if (files.length > 1) saveBlob(`shiftproof_${last.output}.zip`, writeZip(files));
}

// ------------------------------------------------------------------ AI review
async function aiReview() {
  const outEl = $("#ai-out");
  const live = last ? last.items.filter((i) => i.kind !== "error") : [];
  const script = ["pyspark", "cobol", "abap"].includes($("#from").value) ? $("#sql").value : "";
  if (!live.length && !script.trim()) { outEl.textContent = t("ai.need"); outEl.classList.add("on"); return; }
  const key = $("#ai-key").value.trim();
  if (!key) { outEl.textContent = t("ai.needKey"); outEl.classList.add("on"); $("#ai-key").focus(); return; }
  if ($("#ai-remember").checked) localStorage.setItem("sp.key", key); else localStorage.removeItem("sp.key");
  const btn = $("#ai-run"); btn.disabled = true;
  outEl.classList.add("on"); outEl.textContent = t("ai.working");
  let text = "", started = false;
  try {
    const ai = await import("./ai.js?b=" + BUILD);
    try {
      await ai.review({
        apiKey: key, lang: window.SP.lang, items: live, script,
        source: SOURCES[$("#from").value], target: DIALECTS[$("#to").value], output: t("out." + $("#output").value),
        onText: (d) => { if (!started) { started = true; text = ""; } text += d; outEl.innerHTML = rich(text); outEl.scrollTop = outEl.scrollHeight; },
      });
    } catch (err) { outEl.textContent = t("ai.error") + ai.explainError(err); }
  } catch (err) { outEl.textContent = t("ai.error") + String(err.message || err); }
  btn.disabled = false;
}

// ------------------------------------------------------------------ wiring
function fillSelects() {
  $("#from").innerHTML = Object.entries(SOURCES).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
  $("#to").innerHTML = Object.entries(DIALECTS).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
  const q = new URLSearchParams(location.search);
  const from = q.get("from") || localStorage.getItem("sp.from") || "athena";
  const to = q.get("to") || localStorage.getItem("sp.to") || "spark";
  $("#from").value = SOURCES[from] ? from : "athena";
  $("#to").value = DIALECTS[to] ? to : "spark";
  fillOutputs();
  renderPresets();
}
function renderPresets() {
  const label = (f) => f === "pyspark" ? "Glue / PySpark .py" : f === "cobol" ? "COBOL" : f === "abap" ? "SAP ABAP" : SOURCES[f];
  $("#presets").innerHTML = PRESETS.map(([f, to2, o], i) => `<button class="preset" data-i="${i}">${esc(label(f))} → ${esc(to2 === "spark" && o === "glue" ? "AWS Glue" : DIALECTS[to2])}${o === "assessment" ? " · " + esc(t("out.assessment")) : ""}</button>`).join("");
}
function applyPreset(i) {
  const [f, to, o] = PRESETS[i];
  const changedSource = $("#from").value !== f;
  $("#from").value = f; $("#to").value = to; fillOutputs(); $("#output").value = o; syncJobOpts();
  const cur = $("#sql").value;
  if (changedSource || !cur.trim() || Object.values(SAMPLES).includes(cur)) $("#sql").value = sampleFor(f);
  if (f === "abap" && !$("#sapctx").value.trim()) $("#sapctx").value = SAP_CONTEXT_SAMPLE;
  run();
}

document.addEventListener("DOMContentLoaded", () => {
  fillSelects();
  const saved = localStorage.getItem("sp.sql");
  // a saved example from another engine is replaced by this engine's example (links like ?from=cobol)
  const isSample = saved != null && Object.values(SAMPLES).includes(saved);
  $("#sql").value = saved != null && saved.trim() && !(isSample && saved !== sampleFor($("#from").value)) ? saved : sampleFor($("#from").value);
  const k = localStorage.getItem("sp.key"); if (k) { $("#ai-key").value = k; $("#ai-remember").checked = true; }
  $("#convert").addEventListener("click", run);
  $("#sql").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(); }
    if (e.key === "Tab" && !e.shiftKey) { e.preventDefault(); const ta = e.target, s = ta.selectionStart; ta.setRangeText("  ", s, ta.selectionEnd, "end"); }
  });
  $("#sample").addEventListener("click", () => {
    $("#sql").value = sampleFor($("#from").value);
    if ($("#from").value === "abap" && !$("#sapctx").value.trim()) $("#sapctx").value = SAP_CONTEXT_SAMPLE;
    run();
  });
  $("#clear").addEventListener("click", () => { $("#sql").value = ""; localStorage.removeItem("sp.sql"); last = null; render(); $("#sql").focus(); });
  $("#swap").addEventListener("click", () => {
    const f = $("#from").value, to = $("#to").value;
    const converted = last ? last.items.filter((i) => !["error", "procedure", "command"].includes(i.kind)).map(stmt).join("\n\n") : "";
    // SAP ABAP works both ways; the other legacy sources come back as PostgreSQL
    $("#from").value = to === "pyspark" ? "spark" : SOURCES[to] ? to : "postgres"; $("#to").value = f === "pyspark" ? "spark" : (f === "db2" || f === "cobol") ? "postgres" : f;
    fillOutputs();
    if (converted) $("#sql").value = converted;
    run();
  });
  $("#from").addEventListener("change", () => {
    fillOutputs();
    const cur = $("#sql").value;
    if (!cur.trim() || Object.values(SAMPLES).includes(cur)) $("#sql").value = sampleFor($("#from").value);
    if ($("#from").value === "abap" && !$("#sapctx").value.trim()) $("#sapctx").value = SAP_CONTEXT_SAMPLE;
    run();
  });
  $("#to").addEventListener("change", () => { fillOutputs(); run(); });
  $("#output").addEventListener("change", () => { syncJobOpts(); tab = "files"; run(); });
  $("#presets").addEventListener("click", (e) => { const b = e.target.closest(".preset"); if (b) applyPreset(+b.dataset.i); });
  $("#files").addEventListener("change", async (e) => {
    const files = [...e.target.files];
    if (files.some((f) => /\.py$/i.test(f.name))) { $("#from").value = "pyspark"; fillOutputs(); }
    if (files.some((f) => /\.(cbl|cob|cpy|pco|sqb)$/i.test(f.name))) { $("#from").value = "cobol"; fillOutputs(); }
    if (files.some((f) => /\.(bteq|btq)$/i.test(f.name))) { $("#from").value = "teradata"; fillOutputs(); }
    if (files.some((f) => /\.(abap|asddls|ddls|acds|astabldt)$/i.test(f.name))) { $("#from").value = "abap"; fillOutputs(); }
    const py = $("#from").value === "pyspark", cob = $("#from").value === "cobol", sap = $("#from").value === "abap";
    if (sap) {
      // SAP: dictionary files (abapGit .tabl/.dtel XML, DD03L export .csv) go to the SAP context, code to the editor
      const ctx = files.filter((f) => /\.(xml|csv)$/i.test(f.name)), code = files.filter((f) => !/\.(xml|csv)$/i.test(f.name));
      if (ctx.length) $("#sapctx").value = (await Promise.all(ctx.map((f) => f.text()))).join("\n");
      lastFile = code.length ? code[0].name : null;
      if (code.length) $("#sql").value = (await Promise.all(code.map((f) => f.text().then((x) => code.length > 1 ? `*@@shiftproof-file ${f.name}\n${x}` : x)))).join("\n");
      e.target.value = ""; run(); return;
    }
    lastFile = files.length ? files[0].name : null;
    const texts = await Promise.all(files.map((f) => f.text().then((x) => cob ? x : py ? `# file: ${f.name}\n${x}` : `-- file: ${f.name}\n${x.trim().replace(/;\s*$/, "")};`)));
    $("#sql").value = texts.join("\n\n"); e.target.value = ""; run();
  });
  document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => { tab = b.dataset.tab; render(); }));
  $("#out").addEventListener("click", (e) => {
    const c = e.target.closest("[data-copy]");
    if (c) { const [kind, i] = c.dataset.copy.split(":"); copy(kind === "file" ? last.files[+i].content : stmt(last.items[+i])); }
    if (e.target.closest("#dl")) downloadFiles();
    if (e.target.closest("#open-ws")) $("#ws-btn").click();
    if (e.target.closest("#copy-md") && lastMd) copy(lastMd[window.SP.lang] || lastMd.en);
  });
  $("#ai-run").addEventListener("click", aiReview);
  ["#mode", "#db", "#s3", "#sapctx", "#sapclient"].forEach((s) => $(s).addEventListener("change", () => { if (last) run(); }));
  $("#sapctx").value = localStorage.getItem("sp.sapctx") || ($("#from").value === "abap" ? SAP_CONTEXT_SAMPLE : "");
  $("#sapctx").addEventListener("input", () => localStorage.setItem("sp.sapctx", $("#sapctx").value));
  window.SP.onLang(() => { fillOutputs(); renderPresets(); render(); });
  ws.init({ restore: (r) => {
    $("#from").value = r.from; $("#to").value = r.to; fillOutputs();
    if (outputsFor(r.to, r.from).includes(r.output)) $("#output").value = r.output;
    syncJobOpts(); $("#sql").value = r.sql; tab = "report"; run();
  } });
  ws.account.onChange(() => { if (last && last.truncated && ws.account.state().pro) run(); });
  status(t("app.loading"));
  call({ type: "boot" }).then((r) => { if (r.ok) { booted = true; status(t("app.ready")); run(); } else status(t("app.failed") + r.error, true); });
  render();
});

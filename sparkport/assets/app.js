// SparkPort converter page.
const FREE_LIMIT = 3;
const $ = (s) => document.querySelector(s);
const t = (k, v) => window.SP.t(k, v);

const SAMPLE = `-- Example: three Athena views that depend on each other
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
`;

// ------------------------------------------------------------------ engine
let worker = null, seq = 0;
const pending = new Map();
function engine() {
  if (!worker) {
    worker = new Worker(new URL("./worker.js", import.meta.url), { type: "module" });
    worker.onmessage = (e) => { const p = pending.get(e.data.id); if (p) { pending.delete(e.data.id); p(e.data); } };
    worker.onerror = (e) => { for (const [id, p] of pending) { pending.delete(id); p({ ok: false, error: e.message || "worker error" }); } };
  }
  return worker;
}
function call(msg) {
  return new Promise((resolve) => { const id = ++seq; pending.set(id, resolve); engine().postMessage({ id, ...msg }); });
}

// ------------------------------------------------------------------ state
let last = null;      // last result
let lastMs = 0;
let tab = "report";

function status(text, err) { const s = $("#status"); s.textContent = text; s.classList.toggle("err", !!err); }
function toast(text) { const el = $("#toast"); el.textContent = text; el.classList.add("on"); setTimeout(() => el.classList.remove("on"), 1400); }
function esc(s) { return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])); }
// findings are plain text with `code` spans
function rich(s) { return esc(s).replace(/`([^`]+)`/g, "<code>$1</code>"); }

function options() {
  return { mode: $("#mode").value, target_db: $("#db").value, s3_path: $("#s3").value, limit: FREE_LIMIT };
}

async function run() {
  const sql = $("#sql").value;
  localStorage.setItem("sp.sql", sql);
  if (!sql.trim()) { last = null; render(); return; }
  const btn = $("#convert");
  btn.disabled = true;
  status(worker ? t("app.working") : t("app.loading"));
  const r = await call({ type: "convert", sql, options: options() });
  btn.disabled = false;
  if (!r.ok) { status(t("app.failed") + r.error, true); return; }
  last = r.result; lastMs = r.ms;
  status(t("app.done", { n: last.items.length, ms: r.ms }));
  render();
}

// ------------------------------------------------------------------ render
function render() {
  const out = $("#out");
  document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
  if (!last || !last.items.length) { out.innerHTML = `<div class="empty">${esc(t("app.empty"))}</div>`; return; }
  const lang = window.SP.lang;
  let html = "";
  if (last.truncated) html += `<div class="limit">${t("app.limit", { n: last.items.length, total: last.total_statements })}</div>`;
  const c = last.counts;
  html += `<div class="chips">${["error", "warning", "fixed", "info"].filter((k) => c[k]).map((k) => `<span class="chip ${k}">${esc(t("app.cnt." + k, { n: c[k] }))}</span>`).join("")}</div>`;

  if (tab === "report") {
    for (const f of last.batch_findings) html += `<div class="view-card"><div class="finding"><span class="lvl ${f.level}">${esc(t("app.lvl." + f.level))}</span><div>${rich(f[lang])}</div></div></div>`;
    if (last.order.length > 1) html += `<p class="status">${esc(t("app.order", { list: last.order.join(" → ") }))}</p>`;
    for (const it of last.items) {
      const deps = (last.deps[it.name] || []);
      html += `<div class="view-card"><header><b>${esc(it.name)}</b><span class="meta">${esc(t("app.line", { n: it.line }))}${deps.length ? " · " + esc(t("app.dependsOn", { list: deps.join(", ") })) : ""}</span></header>`;
      const order = { error: 0, warning: 1, fixed: 2, info: 3 };
      const fs = [...it.findings].sort((a, b) => order[a.level] - order[b.level]);
      if (!fs.length) html += `<div class="finding none">${esc(t("app.noFindings"))}</div>`;
      for (const f of fs) html += `<div class="finding"><span class="lvl ${f.level}">${esc(t("app.lvl." + f.level))}</span><div>${rich(f[lang])}</div></div>`;
      html += `</div>`;
    }
    html += `<button class="btn ghost small" id="export">${esc(t("app.exportPro"))} <span class="badge">Pro</span></button>`;
  } else if (tab === "sql") {
    last.items.forEach((it, i) => {
      if (it.kind === "error") return;
      html += `<div class="out-head"><b>${esc(it.name)}</b><button class="btn ghost small" data-copy="sql:${i}">${esc(t("app.copy"))}</button></div><pre class="out">${esc(it.spark_sql)};</pre>`;
    });
  } else {
    html += `<div class="out-head"><b>sparkport_glue_job.py</b><button class="btn ghost small" data-copy="job">${esc(t("app.copy"))}</button><button class="btn primary small" id="dl">${esc(t("app.download"))}</button></div><pre class="out">${esc(last.job_py)}</pre>`;
  }
  out.innerHTML = html;
}

async function copy(text) {
  try { await navigator.clipboard.writeText(text); toast(t("app.copied")); }
  catch { const ta = document.createElement("textarea"); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); toast(t("app.copied")); }
}

function download(name, text) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: "text/x-python" }));
  a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

// ------------------------------------------------------------------ AI review
async function aiReview() {
  const outEl = $("#ai-out");
  if (!last || !last.items.some((i) => i.kind !== "error")) { outEl.textContent = t("ai.need"); outEl.classList.add("on"); return; }
  const key = $("#ai-key").value.trim();
  if (!key) { outEl.textContent = t("ai.needKey"); outEl.classList.add("on"); $("#ai-key").focus(); return; }
  if ($("#ai-remember").checked) localStorage.setItem("sp.key", key); else localStorage.removeItem("sp.key");
  const btn = $("#ai-run"); btn.disabled = true;
  outEl.classList.add("on"); outEl.textContent = t("ai.working");
  let text = "", started = false;
  try {
    const ai = await import("./ai.js");
    try {
      await ai.review({
        apiKey: key, lang: window.SP.lang, items: last.items.filter((i) => i.kind !== "error"),
        onText: (d) => { if (!started) { started = true; text = ""; } text += d; outEl.innerHTML = rich(text); outEl.scrollTop = outEl.scrollHeight; },
      });
    } catch (err) { outEl.textContent = t("ai.error") + ai.explainError(err); }
  } catch (err) { outEl.textContent = t("ai.error") + String(err.message || err); }
  btn.disabled = false;
}

// ------------------------------------------------------------------ wiring
document.addEventListener("DOMContentLoaded", () => {
  const saved = localStorage.getItem("sp.sql");
  $("#sql").value = saved != null && saved.trim() ? saved : SAMPLE;
  const k = localStorage.getItem("sp.key"); if (k) { $("#ai-key").value = k; $("#ai-remember").checked = true; }
  $("#convert").addEventListener("click", run);
  $("#sql").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(); }
    if (e.key === "Tab" && !e.shiftKey) { e.preventDefault(); const ta = e.target, s = ta.selectionStart; ta.setRangeText("  ", s, ta.selectionEnd, "end"); }
  });
  $("#sample").addEventListener("click", () => { $("#sql").value = SAMPLE; run(); });
  $("#clear").addEventListener("click", () => { $("#sql").value = ""; localStorage.removeItem("sp.sql"); last = null; render(); $("#sql").focus(); });
  $("#files").addEventListener("change", async (e) => {
    const files = [...e.target.files];
    const texts = await Promise.all(files.map((f) => f.text().then((x) => `-- file: ${f.name}\n${x.trim().replace(/;\s*$/, "")};`)));
    $("#sql").value = texts.join("\n\n"); e.target.value = ""; run();
  });
  document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => { tab = b.dataset.tab; render(); }));
  $("#out").addEventListener("click", (e) => {
    const c = e.target.closest("[data-copy]");
    if (c) { const v = c.dataset.copy; copy(v === "job" ? last.job_py : last.items[+v.split(":")[1]].spark_sql + ";"); }
    if (e.target.closest("#dl")) download("sparkport_glue_job.py", last.job_py);
    if (e.target.closest("#export")) { if (confirmPro()) window.open(window.SP.WAITLIST, "_blank", "noopener"); }
  });
  $("#ai-run").addEventListener("click", aiReview);
  ["#mode", "#db", "#s3"].forEach((s) => $(s).addEventListener("change", () => { if (last) run(); }));
  window.SP.onLang(() => { render(); if (!last) status(worker ? t("app.ready") : ""); });
  // warm the engine in the background, then convert the sample so the page shows a result
  status(t("app.loading"));
  call({ type: "boot" }).then((r) => { if (r.ok) { status(t("app.ready")); run(); } else status(t("app.failed") + r.error, true); });
  render();
});

function confirmPro() {
  const el = $("#toast"); el.textContent = t("proModal"); el.classList.add("on"); setTimeout(() => el.classList.remove("on"), 2200);
  return true;
}

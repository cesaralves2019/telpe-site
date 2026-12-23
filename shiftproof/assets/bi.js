// Shiftproof BI page: a Tableau workbook or a Power BI project converted to the other tool, in this tab.
import * as ws from "./workspace-ui.js?b=20261223a";
import { writeZip, readZip, decodeText } from "./zip.js?b=20261223a";
const BUILD = "20261223a";
const $ = (s) => document.querySelector(s);
const t = (k, v) => window.SP.t(k, v);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const TOOL = { tableau: "Tableau", powerbi: "Power BI" };

// What the engine reads: the workbook XML, or the text files of a Power BI project. Never the data.
const WANT = /\.(twb|tds|tmdl|bim|pbir|pbip|pbism|json)$/i;
const SKIP = /(^|\/)(__MACOSX|node_modules|\.git|StaticResources|\.pbi)\//;
const keep = (p) => WANT.test(p) && !SKIP.test(p) && !p.split("/").some((s) => s.startsWith("."));
const PACKED = /\.(zip|twbx|tdsx)$/i;
const MAX_FILES = 8000, MAX_BYTES = 96 * 1024 * 1024;
const FREE_ROWS = 3;      // rows of the item-by-item assessment shown without Pro

let input = null;         // {name, files: [{path, text}], pbix}
let last = null, runId = 0;

// ------------------------------------------------------------------ engine
let worker = null, seq = 0, booted = false;
const pending = new Map();
function call(msg) {
  if (!worker) {
    worker = new Worker(new URL("./bi-worker.js?b=" + BUILD, import.meta.url), { type: "module" });
    worker.onmessage = (e) => { const p = pending.get(e.data.id); if (p) { pending.delete(e.data.id); p(e.data); } };
    worker.onerror = (e) => { for (const [id, p] of pending) { pending.delete(id); p({ ok: false, error: e.message || "worker error" }); } };
  }
  return new Promise((resolve) => { const id = ++seq; pending.set(id, resolve); worker.postMessage({ id, ...msg }); });
}

function status(text, err) { const s = $("#status"); s.textContent = text; s.classList.toggle("err", !!err); }
function saveBlob(name, blob) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}
const pro = () => ws.account.state().pro;
const slug = (s) => (s || "report").replace(/[^\w.-]+/g, "_").slice(0, 40) || "report";
const fmt = (x) => (window.SP.lang === "pt" ? String(x).replace(".", ",") : String(x));

// ------------------------------------------------------------------ reading what was dropped
async function fromZip(file, keepWhat = keep) {
  const entries = await readZip(file, { keep: keepWhat, maxFiles: MAX_FILES, maxBytes: MAX_BYTES });
  return entries.map((e) => ({ path: e.path, text: decodeText(e.bytes) }));
}
async function fromEntries(entries) {
  const out = [];
  let bytes = 0;
  async function walk(entry, prefix) {
    if (out.length >= MAX_FILES) return;
    if (entry.isFile) {
      const path = prefix + entry.name;
      if (/\.pbix$/i.test(entry.name)) { out.pbix = true; return; }
      if (PACKED.test(entry.name)) { const f = await new Promise((r, j) => entry.file(r, j)); out.push(...await fromZip(f)); return; }
      if (!keep(path)) return;
      const f = await new Promise((r, j) => entry.file(r, j));
      bytes += f.size;
      if (bytes > MAX_BYTES) throw new Error(t("pj.tooBig"));
      out.push({ path, text: decodeText(new Uint8Array(await f.arrayBuffer())) });
    } else if (entry.isDirectory) {
      if (SKIP.test(prefix + entry.name + "/") || entry.name.startsWith(".")) return;
      const reader = entry.createReader();
      for (;;) {
        const batch = await new Promise((r, j) => reader.readEntries(r, j));
        if (!batch.length) break;
        for (const e of batch) await walk(e, prefix + entry.name + "/");
      }
    }
  }
  for (const e of entries) await walk(e, "");
  return out;
}
async function fromFileList(list) {
  const out = [];
  let bytes = 0;
  for (const f of list) {
    const path = f.webkitRelativePath || f.name;
    if (/\.pbix$/i.test(f.name)) { out.pbix = true; continue; }
    if (PACKED.test(f.name)) { out.push(...await fromZip(f)); continue; }
    if (!keep(path)) continue;
    bytes += f.size;
    if (bytes > MAX_BYTES) throw new Error(t("pj.tooBig"));
    out.push({ path, text: decodeText(new Uint8Array(await f.arrayBuffer())) });
  }
  return out;
}
function load(files, name) {
  const isBi = files.some((f) => /\.(twb|tds|tmdl|bim)$/i.test(f.path));
  input = null; last = null; runId++;
  if (!isBi) { renderFiles(); render(); status(t(files.pbix ? "bi.pbix" : "bi.none"), true); return; }
  files.sort((a, b) => a.path.localeCompare(b.path));
  input = { name: name || "report", files };
  renderFiles(); render();
  run();
}
async function take(promise, name) {
  status(t("bi.reading"));
  try { load(await promise, name); }
  catch (err) { status(t("bi.readFail") + String(err.message || err), true); }
}

// ------------------------------------------------------------------ run
async function run() {
  if (!input) return;
  status(booted ? t("bi.working") : t("bi.loading"));
  const mine = ++runId, files = input.files;
  const r = await call({ type: "bi", files, options: { lang: window.SP.lang, name: input.name, database: $("#db").value || "" } });
  if (mine !== runId || !input || input.files !== files) return;
  if (!r.ok) { last = null; render(); status(t("bi.readFail") + r.error, true); return; }
  booted = true;
  last = r.result;
  last.when = new Date();
  $("#r-from").textContent = TOOL[last.source]; $("#r-to").textContent = TOOL[last.target];
  $("#route .bi-eq").textContent = "→"; $("#r-hint").hidden = true;
  status(t("bi.done", { name: last.name, from: TOOL[last.source], to: TOOL[last.target], s: (r.ms / 1000).toFixed(1) }));
  renderFiles(); render();
}

// ------------------------------------------------------------------ render
function renderFiles() {
  const box = $("#filelist");
  $("#clear").hidden = !input;
  $("#drop").classList.toggle("small", !!input);
  if (!input) { box.hidden = true; box.innerHTML = ""; return; }
  box.hidden = false;
  const shown = input.files.slice(0, 200);
  box.innerHTML = `<p class="pj-name"><b>${esc(last ? last.name : input.name)}</b> · ${esc((input.files.length === 1 ? t("pj.nFile") : t("pj.nFiles", { n: input.files.length })))}</p><ul>${shown.map((f) => `<li>${esc(f.path)}</li>`).join("")}${input.files.length > shown.length ? `<li class="more">+ ${input.files.length - shown.length}</li>` : ""}</ul>`;
}
function verdict(ex) {
  return `<div class="pj-verdict risk-${ex.risk}"><p class="v-head">${esc(ex.headline)}</p>
    <p class="v-why"><span class="risk">${esc(t("bi.risk"))}: ${esc(ex.risk_label)}</span> ${esc(ex.why)}</p></div>`;
}
function figures(s, ex, days) {
  return `<div class="pj-figs${days ? " pr-figs" : ""}">
    <div><b>${s.readiness}%</b><span>${esc(t("bi.fReady"))}</span></div>
    <div><b>${s.total}</b><span>${esc(t("bi.fItems"))}</span></div>
    <div><b>${s.review + s.manual}</b><span>${esc(t("bi.fTodo"))}</span></div>
    <div><b>${fmt(days ? ex.days : s.hours)}</b><span>${esc(t(days ? "bi.fDays" : "bi.fHours"))}</span></div>
  </div>
  <div class="pj-bar" role="img" aria-label="${esc(t("pj.barLabel", { a: s.auto, r: s.review, u: 0, m: s.manual }))}">
    <i class="a" style="flex:${s.auto}"></i><i class="r" style="flex:${s.review}"></i><i class="m" style="flex:${s.manual}"></i>
  </div>
  <p class="pj-legend"><span class="a">${esc(t("bi.lAuto", { n: s.auto }))}</span><span class="r">${esc(t("bi.lReview", { n: s.review }))}</span><span class="m">${esc(t("bi.lManual", { n: s.manual }))}</span></p>`;
}
function areas(r, cls) {
  const s = r.summary, n = (lv, set) => r.findings.filter((f) => f.level === lv && set.includes(f.area)).length;
  const M = ["model", "source", "security"], V = ["visual", "interaction"];
  const row = (label, a, b, c) => `<tr><td><b>${esc(label)}</b></td><td class="n">${a}</td><td class="n">${b}</td><td class="n">${c}</td></tr>`;
  return `<table class="${cls}"><thead><tr><th>${esc(t("bi.area"))}</th><th class="n">${esc(t("bi.cAuto"))}</th><th class="n">${esc(t("bi.cReview"))}</th><th class="n">${esc(t("bi.cManual"))}</th></tr></thead><tbody>
    ${row(t("bi.aModel", { t: s.tables, c: s.columns, r: s.relationships }), s.tables + s.relationships, n("review", M), n("manual", M))}
    ${row(t("bi.aCalcs"), s.calc.auto, s.calc.review + n("review", ["calc"]), s.calc.manual + n("manual", ["calc"]))}
    ${row(t("bi.aVisuals"), s.visual.auto, s.visual.review + n("review", V), s.visual.manual + n("manual", V))}</tbody></table>`;
}
const LV = { manual: 2, review: 1, auto: 0 };
const byLevel = (a, b) => LV[b.level] - LV[a.level] || String(a.name || "").localeCompare(String(b.name || ""));
const why = (x) => [...new Set((x.why || []).map((w) => w[window.SP.lang] || w.en))].join(" ");
function findingsHtml(r, limit) {
  const lang = window.SP.lang, ex = r.executive[lang] || r.executive.en;
  const todo = r.findings.filter((f) => f.level !== "auto").sort(byLevel);
  if (!todo.length) return `<p class="bi-note">${esc(t("bi.nothing"))}</p>`;
  const shown = limit ? todo.slice(0, limit) : todo;
  let h = `<div class="view-card">${shown.map((f) => `<div class="finding"><span class="lvl ${f.level}">${esc(t("bi.st." + f.level))}</span><div><b>${esc(ex.areas[f.area] || f.area)}</b><br>${esc(f[lang] || f.en)}</div></div>`).join("")}</div>`;
  if (todo.length > shown.length) h += `<p class="bi-more">${esc(t("bi.more", { n: todo.length - shown.length }))}</p>`;
  return h;
}
function calcsHtml(r, open) {
  if (!r.calcs.length) return "";
  const rows = r.calcs.slice().sort(byLevel).map((c) => {
    const body = `<span class="bi-f"><b>${esc(t("bi.tFrom", { tool: TOOL[r.source] }))}</b>${esc(c.source)}</span><span class="bi-f"><b>${esc(t("bi.tTo", { tool: TOOL[r.target] }))}</b>${esc(c.target)}</span>${why(c) ? `<p class="bi-why">${esc(why(c))}</p>` : ""}`;
    return `<tr><td>${open ? `<b>${esc(c.name)}</b> <span class="k">${esc(t("bi.kind." + c.kind))}</span>${body}` : `<details><summary>${esc(c.name)} <span class="k">${esc(t("bi.kind." + c.kind))}</span></summary>${body}</details>`}</td><td><span class="st ${c.level}">${esc(t("bi.st." + c.level))}</span></td></tr>`;
  }).join("");
  return `<h3 class="bi-h">${esc(t("bi.hCalcs"))}</h3><table class="pj-table calc"><thead><tr><th>${esc(t("bi.tName"))}</th><th>${esc(t("bi.tStatus"))}</th></tr></thead><tbody>${rows}</tbody></table>`;
}
function visualsHtml(r, limit) {
  if (!r.visuals.length) return "";
  const all = r.visuals.slice().sort((a, b) => a.page.localeCompare(b.page) || byLevel(a, b));
  const shown = limit ? all.slice(0, limit) : all;
  let h = `<h3 class="bi-h">${esc(t("bi.hVisuals"))}</h3><table class="pj-table"><thead><tr><th>${esc(t("bi.tPage"))}</th><th>${esc(t("bi.tName"))}</th><th>${esc(t("bi.tStatus"))}</th><th class="cs">${esc(t("bi.tTo", { tool: TOOL[r.target] }))}</th></tr></thead><tbody>
    ${shown.map((v) => `<tr><td>${esc(v.page)}</td><td>${esc(v.name)}${why(v) ? `<p class="bi-why">${esc(why(v))}</p>` : ""}</td><td><span class="st ${v.level}">${esc(t("bi.st." + v.level))}</span></td><td class="cs">${esc(v.to)}</td></tr>`).join("")}</tbody></table>`;
  if (all.length > shown.length) h += `<p class="bi-more">${esc(t("bi.more", { n: all.length - shown.length }))}</p>`;
  return h;
}
// custom SQL converted by the SQL engine because the database moves too
const DB = { tsql: "SQL Server", postgres: "PostgreSQL", mysql: "MySQL", oracle: "Oracle", snowflake: "Snowflake", bigquery: "BigQuery", redshift: "Amazon Redshift", databricks: "Databricks", teradata: "Teradata", athena: "Amazon Athena" };
function sqlHtml(r) {
  if (!r.sql || !r.sql.length) return "";
  const lang = window.SP.lang;
  const rows = r.sql.map((x) => {
    const notes = (x.findings || []).filter((f) => f.level !== "info").map((f) => f[lang] || f.en).join(" ");
    return `<tr><td><details><summary>${esc(x.table)} <span class="k">${esc(DB[x.from] || x.from)} → ${esc(DB[x.to] || x.to)}</span></summary>
      <span class="bi-f"><b>${esc(DB[x.from] || x.from)}</b><span class="bi-sql">${esc(x.source)}</span></span>
      <span class="bi-f"><b>${esc(DB[x.to] || x.to)}</b><span class="bi-sql">${esc(x.target || t("bi.sqlKept"))}</span></span>${notes ? `<p class="bi-why">${esc(notes)}</p>` : ""}</details></td>
      <td><span class="st ${x.level}">${esc(t("bi.st." + x.level))}</span></td></tr>`;
  }).join("");
  return `<h3 class="bi-h">${esc(t("bi.hSql"))}</h3><table class="pj-table calc"><thead><tr><th>${esc(t("bi.tTable"))}</th><th>${esc(t("bi.tStatus"))}</th></tr></thead><tbody>${rows}</tbody></table>`;
}
function modelHtml(r) {
  return `<h3 class="bi-h">${esc(t("bi.hModel"))}</h3><table class="pj-table"><thead><tr><th>${esc(t("bi.tTable"))}</th><th class="n">${esc(t("bi.tCols"))}</th><th>${esc(t("bi.tSource"))}</th></tr></thead><tbody>
    ${r.model.tables.map((x) => `<tr><td class="p">${esc(x.name)}</td><td class="n">${x.columns}</td><td>${esc(x.source || x.kind || "")}</td></tr>`).join("")}</tbody></table>
    ${r.model.relationships.length ? `<p class="bi-note"><b>${esc(t("bi.rels"))}:</b> ${r.model.relationships.map((x) => `<code>${esc(x.from)} → ${esc(x.to)}</code>`).join(" · ")}</p>` : ""}`;
}
function render() {
  const out = $("#out");
  if (!last) { out.innerHTML = `<div class="empty">${esc(t(input ? "bi.waiting" : "bi.empty"))}</div>`; return; }
  const r = last, s = r.summary, ex = r.executive[window.SP.lang] || r.executive.en, isPro = pro();
  const lock = isPro ? "" : ` <span class="tag">Pro</span>`;
  out.innerHTML = verdict(ex) + figures(s, ex) + `<div class="pj-acts">
    <button class="btn primary" id="dl-model">${esc(t("bi.dlModel"))}<span class="bi-free">${esc(t("bi.free"))}</span></button>
    <button class="btn primary" id="dl-full">${esc(t("bi.dlFull"))}${lock}</button>
    <button class="btn ghost" id="dl-pdf">${esc(t("bi.dlPdf"))}${lock}</button>
    <button class="btn ghost" id="dl-md">${esc(t("bi.dlMd"))}${lock}</button>
  </div>
  <div class="limit" id="pro-note" hidden>${t("bi.proNote", { url: "index.html#pricing" })} <button class="linkish" id="open-ws">${esc(t("app.haveLicense"))}</button></div>
  ${r.target === "powerbi" ? `<p class="bi-note bi-open"><b>${esc(t("bi.openT"))}</b> ${esc(t("bi.openPbi", { n: r.full_files.length }))}</p>` : ""}
  <p class="bi-note">${esc(t("bi.whatFree"))}</p>
  <div class="bi-areas">${areas(r, "pj-table")}</div>
  <h3 class="bi-h">${esc(t("bi.hPerson"))}</h3>${findingsHtml(r, isPro ? 0 : FREE_ROWS)}
  ${calcsHtml(r)}${visualsHtml(r, isPro ? 0 : FREE_ROWS)}${sqlHtml(r)}${modelHtml(r)}
  <p class="small pj-how">${esc(t("bi.honest", { to: TOOL[r.target] }))}</p>`;
}

// ------------------------------------------------------------------ deliverables
function needPro() {
  if (pro()) return false;
  const n = $("#pro-note"); n.hidden = false; n.scrollIntoView({ block: "nearest", behavior: "smooth" });
  return true;
}
// one file (a workbook) is handed over as it is, a workbook with its data as a .twbx, a project folder as a .zip
const packTwbx = (files) => writeZip(files.map((f) => ({ path: f.path, content: f.content })));
const isTwbx = (files) => files.length > 1 && files[0].path.endsWith(".twb");
function deliver(files, base) {
  if (isTwbx(files)) return saveBlob(files[0].path + "x", packTwbx(files));
  if (files.length === 1) return saveBlob(files[0].path, new Blob([files[0].content], { type: "application/xml" }));
  saveBlob(base + ".zip", writeZip(files.map((f) => ({ path: base + "/" + f.path, content: f.content }))));
}
const reportMd = () => last.report[window.SP.lang] || last.report.en;
function downloadModel() { deliver(last.model_files, slug(last.name) + "_" + last.target + "_model"); }
async function downloadFull() {
  if (needPro()) return;
  let files = last.full_files;
  if (isTwbx(files)) files = [{ path: files[0].path + "x", content: new Uint8Array(await packTwbx(files).arrayBuffer()) }];
  files = files.concat([{ path: "shiftproof_assessment.md", content: reportMd() }]);
  saveBlob(slug(last.name) + "_" + last.target + ".zip", writeZip(files.map((f) => ({ path: slug(last.name) + "_" + last.target + "/" + f.path, content: f.content }))));
}
function downloadMd() {
  if (needPro()) return;
  saveBlob(slug(last.name) + "_assessment.md", new Blob([reportMd()], { type: "text/markdown" }));
}
// The PDF is the browser's own "Save as PDF". Page 1 is for whoever decides; the rest is for the team.
function printReport() {
  if (needPro()) return;
  const r = last, s = r.summary, lang = window.SP.lang, ex = r.executive[lang] || r.executive.en;
  const date = r.when.toLocaleString(lang === "pt" ? "pt-BR" : "en-GB", { dateStyle: "long", timeStyle: "short" });
  const head = `<header class="pr-head"><span class="mark" aria-hidden="true"><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b></span><span>Shiftproof</span><span class="pr-date">${esc(date)}</span></header>`;
  let h = `<section class="pr-page">${head}
  <p class="pr-kicker">${esc(t("bi.prKicker"))}</p>
  <h1>${esc(t("bi.prTitle", { from: TOOL[r.source], to: TOOL[r.target] }))}</h1>
  <p class="pr-sub"><b>${esc(r.name)}</b> · ${esc(t("bi.prSub", { t: s.tables, c: s.calcs, v: s.visuals, p: s.pages }))}</p>
  ${verdict(ex)}${figures(s, ex, true)}
  <h2>${esc(t("bi.prWhere"))}</h2>${areas(r, "pr-themes")}
  <h2>${esc(t("bi.hPerson"))}</h2>${findingsHtml(r, 8)}
  <h2>${esc(t("bi.prPlan"))}</h2><ol class="pr-plan">${ex.steps.map((x) => `<li><span>${esc(x)}</span></li>`).join("")}</ol>
  </section>
  <section class="pr-page pr-details">${head}<h1 class="pr-h1s">${esc(t("bi.prDetails"))}</h1>
  <h2>${esc(t("bi.hPerson"))}</h2>${findingsHtml(r, 0)}
  ${calcsHtml(r, true)}${visualsHtml(r, 0)}${modelHtml(r)}
  <h2>${esc(t("bi.prMethod"))}</h2><p class="pr-method">${esc(t("bi.prMethodText"))}</p><p class="pr-method">${esc(t("bi.honest", { to: TOOL[r.target] }))}</p>
  <p class="pr-foot">${esc(t("bi.prFoot", { v: r.engine }))}</p></section>`;
  $("#print").innerHTML = h.replace(/<h3 class="bi-h">/g, "<h2>").replace(/<\/h3>/g, "</h2>");
  const title = document.title;
  document.title = `${slug(r.name)}_shiftproof_bi_report`;
  window.addEventListener("afterprint", () => { document.title = title; $("#print").innerHTML = ""; }, { once: true });
  window.print();
}

// ------------------------------------------------------------------ prove the numbers
const csv = { a: null, b: null };
let proof = null;
async function pickCsv(which, file) {
  csv[which] = { name: file.name, text: decodeText(new Uint8Array(await file.arrayBuffer())) };
  const l = $("#csv-" + which + "-l"); l.textContent = file.name; l.parentElement.classList.add("has");
  if (!csv.a || !csv.b) return;
  $("#prove-out").innerHTML = `<p>${esc(t("bi.working"))}</p>`;
  const r = await call({ type: "compare", a: csv.a.text, b: csv.b.text });
  proof = r.ok ? r.result : { ok: false, error: r.error };
  renderProof();
}
function renderProof() {
  const box = $("#prove-out");
  if (!proof) { box.innerHTML = ""; return; }
  if (!proof.ok) { box.innerHTML = `<p class="bi-pv diff">${esc(t("bi.pvFail") + proof.error)}</p>`; return; }
  const p = proof, num = (x) => (x == null ? "" : Number(x).toLocaleString(window.SP.lang === "pt" ? "pt-BR" : "en-GB", { maximumFractionDigits: 4 }));
  let h = `<p class="bi-pv${p.same ? "" : " diff"}">${esc(p.same ? t("bi.pvSame", { n: p.matched }) : t("bi.pvDiff", { d: p.different, a: p.n_only_a, b: p.n_only_b }))}</p>
  <table class="pj-table"><thead><tr><th>${esc(t("bi.pvTotals"))}</th><th class="n">${esc(t("bi.pvA"))}</th><th class="n">${esc(t("bi.pvB"))}</th></tr></thead><tbody>
  ${p.totals.map((x) => `<tr><td>${esc(x.a_name)}${x.a_name !== x.b_name ? ` / ${esc(x.b_name)}` : ""}</td><td class="n">${num(x.a)}</td><td class="n"><span class="st ${x.same ? "auto" : "manual"}">${num(x.b)}</span></td></tr>`).join("")}</tbody></table>`;
  if (p.diffs.length) h += `<table class="pj-table"><thead><tr><th>${esc(t("bi.pvKey"))}</th><th>${esc(t("bi.pvCol"))}</th><th class="n">${esc(t("bi.pvA"))}</th><th class="n">${esc(t("bi.pvB"))}</th></tr></thead><tbody>
  ${p.diffs.slice(0, 50).map((d) => `<tr><td>${esc(d.key.join(" · "))}</td><td>${esc(d.column)}</td><td class="n">${num(d.a)}</td><td class="n">${num(d.b)}</td></tr>`).join("")}</tbody></table>`;
  const only = (rows, label) => (rows.length ? `<p class="bi-note"><b>${esc(label)}:</b> ${rows.slice(0, 20).map((k) => esc(k.join(" · "))).join("; ")}${rows.length > 20 ? " …" : ""}</p>` : "");
  h += only(p.only_a, t("bi.pvOnlyA")) + only(p.only_b, t("bi.pvOnlyB")) + `<p class="bi-note">${esc(t("bi.pvTol", { p: fmt(p.tolerance * 100) }))}</p>`;
  box.innerHTML = h;
}

// ------------------------------------------------------------------ wiring
document.addEventListener("DOMContentLoaded", () => {
  const drop = $("#drop");
  ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, () => drop.classList.remove("over")));
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    const items = [...(e.dataTransfer.items || [])].map((i) => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
    const files = [...(e.dataTransfer.files || [])];
    const name = files.length === 1 ? files[0].name.replace(/\.[^.]+$/, "") : "report";
    if (items.length) take(fromEntries(items), name); else if (files.length) take(fromFileList(files), name);
  });
  drop.addEventListener("click", () => $("#pick-files").click());
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#pick-files").click(); } });
  $("#pick-dir").addEventListener("change", (e) => { const l = [...e.target.files]; e.target.value = ""; if (l.length) take(fromFileList(l), "report"); });
  $("#pick-files").addEventListener("change", (e) => {
    const l = [...e.target.files]; e.target.value = "";
    if (l.length) take(fromFileList(l), l.length === 1 ? l[0].name.replace(/\.[^.]+$/, "") : "report");
  });
  // the samples carry their own made-up data; the data of a report someone drops is never read
  const sample = (file) => take(fetch(new URL("../samples/" + file + "?b=" + BUILD, import.meta.url))
    .then((r) => { if (!r.ok) throw new Error("sample " + r.status); return r.blob(); })
    .then((b) => fromZip(b, (p) => keep(p) || p.endsWith(".csv"))), "superstore");
  $("#sample").addEventListener("click", () => sample("superstore.twbx"));
  $("#sample-pbi").addEventListener("click", () => sample("superstore-powerbi.zip"));
  // the database moves too: the same files again, with the SQL engine on the custom SQL
  $("#db").addEventListener("change", () => { if (input) run(); });
  $("#clear").addEventListener("click", () => {
    input = null; last = null; runId++;
    $("#r-from").textContent = "Tableau"; $("#r-to").textContent = "Power BI"; $("#route .bi-eq").textContent = "⇄"; $("#r-hint").hidden = false;
    renderFiles(); render(); status(booted ? t("bi.ready") : "");
  });
  $("#csv-a").addEventListener("change", (e) => { const f = e.target.files[0]; e.target.value = ""; if (f) pickCsv("a", f); });
  $("#csv-b").addEventListener("change", (e) => { const f = e.target.files[0]; e.target.value = ""; if (f) pickCsv("b", f); });
  $("#out").addEventListener("click", (e) => {
    if (e.target.closest("#dl-model")) downloadModel();
    if (e.target.closest("#dl-full")) downloadFull();
    if (e.target.closest("#dl-pdf")) printReport();
    if (e.target.closest("#dl-md")) downloadMd();
    if (e.target.closest("#open-ws")) $("#ws-btn").click();
  });
  window.SP.onLang(() => {
    renderFiles(); render(); renderProof();
    if (csv.a) $("#csv-a-l").textContent = csv.a.name;
    if (csv.b) $("#csv-b-l").textContent = csv.b.name;
    if (last) status(""); else if (booted) status(t("bi.ready"));
  });
  // history entries belong to the SQL converter: open them there
  ws.init({ restore: (r) => {
    localStorage.setItem("sp.sql", r.sql);
    location.href = `app.html?from=${encodeURIComponent(r.from)}&to=${encodeURIComponent(r.to)}`;
  } });
  ws.account.onChange(() => { if (last) render(); });
  status(t("bi.loading"));
  call({ type: "boot" }).then((r) => {
    if (r.ok) { booted = true; if (!input) status(t("bi.ready")); }
    else status(t("app.failed") + r.error, true);
  });
  render();
});

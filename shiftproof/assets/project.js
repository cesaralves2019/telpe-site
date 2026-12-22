// Shiftproof project page: a whole folder or .zip converted at once, in this tab.
import * as ws from "./workspace-ui.js?b=20261222e";
import { writeZip, readZip, decodeText } from "./zip.js?b=20261222e";
import { TARGETS as DIALECTS, SOURCES, outputsFor, showLevel } from "./routes.js?b=20261222e";
const BUILD = "20261222e";
const $ = (s) => document.querySelector(s);
const t = (k, v) => window.SP.t(k, v);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const rich = (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>");

// What counts as code in a project. Everything else (README, images, lock files) is left out.
const CODE = /\.(sql|hql|py|cbl|cob|cpy|pco|sqb|bteq|btq|ddl|prc|pks|pkb|abap|asddls|ddls|acds|astabldt)$/i;
// SAP dictionary files (abapGit table / data element XML, DD03L export): read as context for ABAP code
const SAP_CTX = /\.(tabl|dtel|ttyp)\.xml$|\.csv$/i;
// Folders that are never the user's own code.
const SKIP = /(^|\/)(__MACOSX|node_modules|\.git|\.venv|venv|target|dbt_packages|logs)\//;
const MAX_FILES = 5000, MAX_BYTES = 64 * 1024 * 1024;
// dbt projects also carry YAML, seeds and docs: they are read too, and copied into the converted project
const DBT_EXTRA = /\.(ya?ml|csv|md)$/i;
const keep = (p) => (CODE.test(p) || DBT_EXTRA.test(p)) && !SKIP.test(p) && !p.split("/").some((s) => s.startsWith("."));
const isDbt = (files) => files.some((f) => /(^|\/)dbt_project\.yml$/.test(f.path));

let project = null;   // {name, files: [{path, text}], skipped}
let last = null, lastMs = 0, runId = 0;

// ------------------------------------------------------------------ engine (same worker as the converter)
let worker = null, seq = 0, booted = false;
const pending = new Map();
function call(msg) {
  if (!worker) {
    worker = new Worker(new URL("./worker.js?b=" + BUILD, import.meta.url), { type: "module" });
    worker.onmessage = (e) => { const p = pending.get(e.data.id); if (p) { pending.delete(e.data.id); p(e.data); } };
    worker.onerror = (e) => { for (const [id, p] of pending) { pending.delete(id); p({ ok: false, error: e.message || "worker error" }); } };
  }
  return new Promise((resolve) => { const id = ++seq; pending.set(id, resolve); worker.postMessage({ id, ...msg }); });
}

function status(text, err) { const s = $("#status"); s.textContent = text; s.classList.toggle("err", !!err); }
function toast(text, ms) { const el = $("#toast"); el.textContent = text; el.classList.add("on"); setTimeout(() => el.classList.remove("on"), ms || 1600); }
function saveBlob(name, blob) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}
// the demo project (sample code, nobody's data) shows every Pro deliverable without a key
const pro = () => ws.account.state().pro || !!(project && project.demo);
const slug = (s) => (s || "project").replace(/[^\w.-]+/g, "_").slice(0, 60) || "project";

// ------------------------------------------------------------------ selects
function fillSelects() {
  const q = new URLSearchParams(location.search);
  const from = q.get("from") || localStorage.getItem("sp.from") || "athena";
  const to = q.get("to") || localStorage.getItem("sp.to") || "spark";
  $("#from").innerHTML = Object.entries(SOURCES).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
  $("#to").innerHTML = Object.entries(DIALECTS).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
  $("#from").value = SOURCES[from] ? from : "athena";
  $("#to").value = DIALECTS[to] ? to : "spark";
  fillOutputs();
}
function fillOutputs() {
  const sel = $("#output"), prev = sel.value || localStorage.getItem("sp.output");
  // a dbt project has one output: the same project, models and macros converted
  const outs = project && project.dbt ? ["dbt_project"] : outputsFor($("#to").value, $("#from").value).filter((o) => o !== "assessment" && o !== "parity");
  sel.innerHTML = outs.map((o) => `<option value="${o}">${esc(t("out." + o))}</option>`).join("");
  sel.value = outs.includes(prev) ? prev : outs[0];
  showLevel($("#level"), $("#from").value, $("#to").value);
}
// The source follows the files: .py is PySpark, COBOL is COBOL, BTEQ is Teradata. Plain .sql keeps the choice.
function guessSource(files) {
  const n = (re) => files.filter((f) => re.test(f.path)).length;
  const cob = n(/\.(cbl|cob|cpy|pco|sqb)$/i), py = n(/\.py$/i), bteq = n(/\.(bteq|btq)$/i), plsql = n(/\.(pks|pkb|prc)$/i);
  const sap = n(/\.(abap|asddls|ddls|acds|astabldt)$/i) + n(SAP_CTX);
  const best = Math.max(cob, py, bteq, plsql, sap);
  if (!best || best < files.length / 2) return null;
  return best === cob ? "cobol" : best === py ? "pyspark" : best === bteq ? "teradata" : best === sap ? "abap" : "oracle";
}

// ------------------------------------------------------------------ reading what was dropped
async function fromEntries(entries) {
  const out = [];
  let bytes = 0;
  async function walk(entry, prefix) {
    if (out.length >= MAX_FILES) return;
    if (entry.isFile) {
      const path = prefix + entry.name;
      if (/\.zip$/i.test(entry.name)) { const f = await new Promise((r, j) => entry.file(r, j)); out.push(...(await fromZip(f)).map((x) => ({ ...x, path: path.replace(/\.zip$/i, "") + "/" + x.path }))); return; }
      if (!keep(path)) return;
      const f = await new Promise((r, j) => entry.file(r, j));
      bytes += f.size;
      if (bytes > MAX_BYTES) throw new Error(t("pj.tooBig"));
      out.push({ path, text: decodeText(new Uint8Array(await f.arrayBuffer())) });
    } else if (entry.isDirectory) {
      if (SKIP.test(prefix + entry.name + "/") || entry.name.startsWith(".")) return;
      const reader = entry.createReader();
      // readEntries hands out at most 100 at a time: keep asking until it returns nothing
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
async function fromZip(file) {
  const entries = await readZip(file, { keep, maxFiles: MAX_FILES, maxBytes: MAX_BYTES });
  return entries.map((e) => ({ path: e.path, text: decodeText(e.bytes) }));
}
async function fromFileList(list) {
  const out = [];
  let bytes = 0;
  for (const f of list) {
    const path = f.webkitRelativePath || f.name;
    if (/\.zip$/i.test(f.name)) { out.push(...await fromZip(f)); continue; }
    if (!keep(path)) continue;
    bytes += f.size;
    if (bytes > MAX_BYTES) throw new Error(t("pj.tooBig"));
    out.push({ path, text: decodeText(new Uint8Array(await f.arrayBuffer())) });
  }
  return out;
}
// One folder at the top of everything is the project's name; it is taken off the paths.
function load(files, name, demo = false) {
  if (files.length > MAX_FILES) throw new Error(t("pj.tooMany", { n: MAX_FILES }));
  const tops = new Set(files.map((f) => f.path.split("/")[0]));
  if (tops.size === 1 && files.every((f) => f.path.includes("/"))) {
    name = [...tops][0];
    files = files.map((f) => ({ ...f, path: f.path.slice(name.length + 1) }));
  }
  const dbt = isDbt(files);
  if (!dbt) files = files.filter((f) => CODE.test(f.path) || (SAP_CTX.test(f.path) && files.some((g) => /\.(abap|asddls|ddls|acds|astabldt)$/i.test(g.path))));
  files.sort((a, b) => a.path.localeCompare(b.path));
  project = { name: name || "project", files, dbt, demo };
  fillOutputs();
  last = null;
  const g = dbt || demo ? null : guessSource(files);
  if (g && g !== $("#from").value) { $("#from").value = g; if (g === "cobol" && $("#to").value === "spark") $("#to").value = "oracle"; if (g === "abap" && $("#to").value === "abap") $("#to").value = "snowflake"; fillOutputs(); }
  renderFiles(); render();
  if (!files.length) { status(t("pj.none"), true); return; }
  run();
}
// The Northbay sample warehouse from the demo page (demo/northbay), PostgreSQL to Databricks.
async function loadDemo() {
  status(t("pj.reading"));
  try {
    const m = await (await fetch("demo/northbay/manifest.json")).json();
    const files = await Promise.all(m.files.map(async (p) => ({ path: p, text: await (await fetch("demo/northbay/" + p)).text() })));
    $("#from").value = m.source; $("#to").value = m.target; fillOutputs();
    if ([...$("#output").options].some((o) => o.value === "databricks")) $("#output").value = "databricks";
    load(files, m.name, true);
  } catch (err) { status(t("pj.readFail") + String(err.message || err), true); }
}
async function take(promise, name) {
  status(t("pj.reading"));
  try { load(await promise, name); }
  catch (err) { status(t("pj.readFail") + String(err.message || err), true); }
}

// ------------------------------------------------------------------ run
async function run() {
  if (!project || !project.files.length) return;
  localStorage.setItem("sp.from", $("#from").value); localStorage.setItem("sp.to", $("#to").value); localStorage.setItem("sp.output", $("#output").value);
  const btn = $("#convert");
  btn.disabled = true;
  status(booted ? t("pj.working", { n: project.files.length }) : t("app.loading"));
  const opts = { source: $("#from").value, target: $("#to").value, output: $("#output").value, lang: window.SP.lang,
                 mode: "materialize", target_db: "analytics", s3_path: "s3://your-bucket/warehouse" };
  const mine = ++runId, files = project.files;
  const r = await call({ type: "project", files, options: opts });
  // a later run (new project, other route, language) has started: this answer is out of date
  if (mine !== runId || !project || project.files !== files) return;
  btn.disabled = false;
  if (!r.ok) { status(t("app.failed") + r.error, true); return; }
  booted = true;
  last = r.result; lastMs = r.ms;
  last.route = { from: SOURCES[opts.source], to: DIALECTS[opts.target] };
  last.when = new Date();
  status(t("pj.done", { f: last.summary.files, n: last.summary.statements, s: (r.ms / 1000).toFixed(1) }));
  render();
}

// ------------------------------------------------------------------ render
const ST = { error: "manual", procedure: "manual", warning: "check", unverified: "unverified", fixed: "fixed", clean: "ready" };
function renderFiles() {
  const box = $("#filelist");
  $("#clear").hidden = !project;
  $("#drop").classList.toggle("small", !!project);
  if (!project) { box.hidden = true; box.innerHTML = ""; return; }
  box.hidden = false;
  const shown = project.files.slice(0, 400);
  box.innerHTML = `<p class="pj-name"><b>${esc(project.name)}</b> · ${esc((project.files.length === 1 ? t("pj.nFile") : t("pj.nFiles", { n: project.files.length })))}${project.dbt ? ` <span class="tag dbt">dbt</span>` : ""}</p><ul>${shown.map((f) => `<li>${esc(f.path)}</li>`).join("")}${project.files.length > shown.length ? `<li class="more">+ ${project.files.length - shown.length}</li>` : ""}</ul>`;
}
// hours and days are estimates: always a range
const span = (x, k = "hours") => `${fmt(x[k + "_low"])}–${fmt(x[k + "_high"])}`;
const pct = (x) => (x == null ? "–" : x + "%");
function bar(s) {
  const n = { a: s.auto, r: s.review, u: s.unverified, m: s.manual };
  return `<div class="pj-bar" role="img" aria-label="${esc(t("pj.barLabel", n))}">
    <i class="a" style="flex:${s.auto}"></i><i class="r" style="flex:${s.review}"></i><i class="u" style="flex:${s.unverified}"></i><i class="m" style="flex:${s.manual}"></i>
  </div>
  <p class="pj-legend"><span class="a">${esc(t("pj.lAuto", { n: s.auto }))}</span><span class="r">${esc(t("pj.lReview", { n: s.review }))}</span>${s.unverified ? `<span class="u">${esc(t("pj.lUnverified", { n: s.unverified }))}</span>` : ""}<span class="m">${esc(t("pj.lManual", { n: s.manual }))}</span></p>`;
}
function figures(s) {
  return `<div class="pj-figs">
    <div><b>${pct(s.readiness)}</b><span>${esc(t("pj.fReady"))}</span></div>
    <div><b>${s.files}</b><span>${esc(t("pj.fFiles"))}</span></div>
    <div><b>${s.statements}</b><span>${esc(t("pj.fStmts"))}</span></div>
    <div><b>${span(s)}</b><span>${esc(t("pj.fHours"))}</span></div>
  </div>
  ${bar(s)}`;
}
function render() {
  const out = $("#out");
  if (!last) { out.innerHTML = `<div class="empty">${esc(t(project ? "pj.waiting" : "pj.empty"))}</div>`; return; }
  const s = last.summary, lang = window.SP.lang;
  let h = verdict(last.executive) + figures(s);
  if (project && project.demo) h += `<p class="pj-dbt">${t("pj.demoNote")}</p>`;
  if (last.dbt) h += `<p class="pj-dbt">${esc(t("pj.dbtLine", { p: last.dbt.project, m: s.models, k: s.macros, a: last.dbt.adapter }))}</p>`;
  const lock = pro() ? "" : ` <span class="tag">Pro</span>`;
  h += `<div class="pj-acts">
    <button class="btn primary" id="dl-zip">${esc(t("pj.dlZip"))}${lock}</button>
    <button class="btn primary" id="dl-pdf">${esc(t("pj.dlPdf"))}${lock}</button>
    <button class="btn ghost" id="dl-md">${esc(t("pj.dlMd"))}</button>
  </div>
  <div class="limit" id="pro-note" hidden>${t("pj.proNote", { url: "index.html#pricing" })} <button class="linkish" id="open-ws">${esc(t("app.haveLicense"))}</button></div>`;
  const ins = last.inputs || [];
  h += `<div class="pj-copy"><h3>${esc(t("pj.copyT"))}${lock}</h3>
    <p>${esc(ins.length ? t("pj.copyS", { n: ins.length }) : t("pj.copyNone"))}</p>
    ${ins.length ? `<p class="pj-ins">${ins.slice(0, 30).map((x) => `<code>${esc(x)}</code>`).join(" ")}${ins.length > 30 ? " …" : ""}</p>` : ""}
    <label class="pj-stage"><span>${esc(t("pj.stage"))}</span><input id="stage" spellcheck="false" autocomplete="off" placeholder="s3://your-bucket/shiftproof/" value="${esc(localStorage.getItem("sp.stage") || "")}"></label>
    <button class="btn ghost" id="dl-kit">${esc(t("pj.dlKit"))}${lock}</button>
  </div>`;
  if (last.route_note) h += `<div class="view-card"><div class="finding"><span class="lvl info">${esc(t("app.lvl.info"))}</span><div>${rich(last.route_note[lang])}</div></div></div>`;
  if (last.batch_findings.length) h += `<div class="view-card">${last.batch_findings.map((f) => `<div class="finding"><span class="lvl ${f.level}">${esc(t("app.lvl." + f.level))}</span><div>${rich(f[lang])}</div></div>`).join("")}</div>`;
  h += `<table class="pj-table"><thead><tr><th>${esc(t("pj.tFile"))}</th><th>${esc(t("pj.tStatus"))}</th><th class="n cs">${esc(t("pj.tStmts"))}</th><th class="n">${esc(t("pj.tReady"))}</th><th class="n">${esc(t("pj.tHours"))}</th></tr></thead><tbody>`;
  for (const f of last.per_file) {
    const st = ST[f.status] || "check";
    h += `<tr><td class="p">${f.findings.length ? `<details><summary>${esc(f.path)}</summary>${f.findings.map((x) => `<div class="finding"><span class="lvl ${x.level}">${esc(t("app.lvl." + x.level))}</span><div>${x.name ? `<b>${esc(x.name)}</b>` : ""}${x.line ? " · " + esc(t("app.line", { n: x.line })) : ""}${x.name || x.line ? "<br>" : ""}${rich(x[lang])}</div></div>`).join("")}</details>` : esc(f.path)}</td>
      <td><span class="st ${st}">${esc(t("pj.st." + st))}</span></td><td class="n cs">${f.statements}</td><td class="n">${pct(f.readiness)}</td><td class="n">${span(f)}</td></tr>`;
  }
  h += `</tbody></table><p class="small pj-how">${esc(t("pj.how"))}</p>`;
  out.innerHTML = h;
}

// ------------------------------------------------------------------ deliverables
function needPro() {
  if (pro()) return false;
  const n = $("#pro-note"); n.hidden = false; n.scrollIntoView({ block: "nearest", behavior: "smooth" });
  return true;
}
async function kitFiles() {
  const stage = ($("#stage") && $("#stage").value.trim()) || "";
  localStorage.setItem("sp.stage", stage);
  const r = await call({ type: "kit", tables: last.inputs || [], options: { source: $("#from").value, target: $("#to").value, stage, lang: window.SP.lang } });
  return r.ok ? r.result.files : [];
}
// the converted project, with the data copy kit in copy/: the whole migration in one download
async function downloadZip() {
  if (needPro()) return;
  const base = slug(project.name) + "_" + $("#to").value;
  const files = last.files.concat(await kitFiles());
  saveBlob(base + ".zip", writeZip(files.map((f) => ({ path: base + "/" + f.path, content: f.content }))));
}
async function downloadKit() {
  if (needPro()) return;
  const base = slug(project.name) + "_copy_" + $("#to").value;
  saveBlob(base + ".zip", writeZip((await kitFiles()).map((f) => ({ path: base + "/" + f.path.replace(/^copy\//, ""), content: f.content }))));
}
function downloadMd() {
  const md = last.files.find((f) => f.path === "shiftproof_assessment.md");
  if (md) saveBlob(slug(project.name) + "_assessment.md", new Blob([md.content], { type: "text/markdown" }));
}
// The PDF is the browser's own "Save as PDF": a print-only report, no library and nothing uploaded.
// Page 1 is for whoever decides (verdict, risk, effort, plan); the pages after it are for the engineers.
const fmt = (x) => (window.SP.lang === "pt" ? String(x).replace(".", ",") : String(x));
function verdict(ex) {
  if (!ex) return "";
  return `<div class="pj-verdict risk-${ex.risk}"><p class="v-head">${esc(ex.headline)}</p>
    <p class="v-why"><span class="risk">${esc(t("pr.risk"))}: ${esc(ex.risk_label)}</span> ${esc(ex.why)}</p></div>`;
}
function fileRows(list) {
  return list.map((f) => { const st = ST[f.status] || "check"; return `<tr><td class="p">${esc(f.path)}</td><td><span class="st ${st}">${esc(t("pj.st." + st))}</span></td><td class="n cs">${f.statements}</td><td class="n">${pct(f.readiness)}</td><td class="n">${span(f)}</td></tr>`; }).join("");
}
function printReport() {
  if (needPro()) return;
  const s = last.summary, lang = window.SP.lang, ex = last.executive || null;
  const date = last.when.toLocaleString(lang === "pt" ? "pt-BR" : "en-GB", { dateStyle: "long", timeStyle: "short" });
  const head = `<header class="pr-head"><span class="mark" aria-hidden="true"><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b></span><span>Shiftproof</span><span class="pr-date">${esc(date)}</span></header>`;
  const thead = `<thead><tr><th>${esc(t("pj.tFile"))}</th><th>${esc(t("pj.tStatus"))}</th><th class="n cs">${esc(t("pj.tStmts"))}</th><th class="n">${esc(t("pj.tReady"))}</th><th class="n">${esc(t("pj.tHours"))}</th></tr></thead>`;
  const ins = last.inputs || [];

  // ---- page 1: the decision
  let h = `<section class="pr-page">${head}
  <p class="pr-kicker">${esc(t("pr.kicker"))}</p>
  <h1>${esc(t("pr.title"))}</h1>
  <p class="pr-sub"><b>${esc(project.name)}</b> · ${esc(last.route.from)} → ${esc(last.route.to)} · ${esc(t("out." + last.output))}</p>
  ${verdict(ex)}
  <div class="pj-figs pr-figs">
    <div><b>${pct(s.readiness)}</b><span>${esc(t("pj.fReady"))}</span></div>
    <div><b>${ex ? span(ex, "days") : span(s)}</b><span>${esc(t(ex ? "pr.fDays" : "pj.fHours"))}</span></div>
    <div><b>${s.files}</b><span>${esc(t("pj.fFiles"))}</span></div>
    <div><b>${s.statements}</b><span>${esc(t("pj.fStmts"))}</span></div>
  </div>
  ${bar(s)}`;
  if (ex && ex.themes.length) {
    h += `<h2>${esc(t("pr.where"))}</h2><table class="pr-themes"><thead><tr><th>${esc(t("pr.area"))}</th><th class="n">${esc(t("pr.toCheck"))}</th><th class="n">${esc(t("pr.autoFixed"))}</th><th>${esc(t("pr.means"))}</th></tr></thead><tbody>
    ${ex.themes.map((x) => `<tr><td><b>${esc(x.label)}</b></td><td class="n">${x.check}</td><td class="n">${x.fixed}</td><td>${esc(x.impact)}</td></tr>`).join("")}</tbody></table>`;
  }
  if (ex) {
    h += `<h2>${esc(t("pr.plan"))}</h2><ol class="pr-plan">${ex.phases.map((p) => `<li><b>${esc(p.name)}</b>${p.hours != null ? ` <span class="h">${esc(span(p))} h</span>` : ""}<br><span>${esc(p.detail)}</span></li>`).join("")}</ol>`;
  }
  const hard = last.per_file.filter((f) => f.status !== "clean" && f.status !== "fixed").slice().sort((a, b) => b.hours - a.hours).slice(0, 5);
  if (hard.length) h += `<h2>${esc(t("pr.hardest"))}</h2><table class="pj-table">${thead}<tbody>${fileRows(hard)}</tbody></table>`;
  h += `<p class="pr-proof">${esc(t("pr.proof"))}</p></section>`;

  // ---- the details, for the engineers
  h += `<section class="pr-page pr-details">${head}<h1 class="pr-h1s">${esc(t("pr.details"))}</h1>
  <h2>${esc(t("pr.files"))}</h2><table class="pj-table">${thead}<tbody>${fileRows(last.per_file)}</tbody></table>`;
  const todo = last.per_file.filter((f) => f.findings.length);
  h += `<h2>${esc(t("pr.todo"))}</h2>`;
  if (!todo.length && !last.batch_findings.length) h += `<p>${esc(t("pr.nothing"))}</p>`;
  for (const f of last.batch_findings) h += `<div class="finding"><span class="lvl ${f.level}">${esc(t("app.lvl." + f.level))}</span><div>${rich(f[lang])}</div></div>`;
  for (const f of todo) {
    h += `<section class="pr-file"><h3>${esc(f.path)}</h3>${f.findings.map((x) => `<div class="finding"><span class="lvl ${x.level}">${esc(t("app.lvl." + x.level))}</span><div>${x.name ? `<b>${esc(x.name)}</b>` : ""}${x.line ? " · " + esc(t("app.line", { n: x.line })) : ""}${x.name || x.line ? "<br>" : ""}${rich(x[lang])}</div></div>`).join("")}</section>`;
  }
  if (ins.length) h += `<h2>${esc(t("pj.copyT"))}</h2><p>${esc(t("pj.copyS", { n: ins.length }))}</p><p class="pr-ins">${ins.map((x) => `<code>${esc(x)}</code>`).join(" ")}</p>`;
  h += `<h2>${esc(t("pr.next"))}</h2><ol class="pr-next"><li>${esc(t("pr.n1"))}</li><li>${esc(t("pr.n3"))}</li><li>${esc(t("pr.n4"))}</li><li>${esc(t("pr.n2"))}</li></ol>
  <h2>${esc(t("pr.method"))}</h2><p class="pr-method">${esc(t("pr.methodText"))}</p>
  <p class="pr-foot">${esc(t("pr.foot", { v: last.engine }))}</p></section>`;
  $("#print").innerHTML = h;
  const title = document.title;
  document.title = `${slug(project.name)}_shiftproof_report`;   // the PDF's default file name
  window.addEventListener("afterprint", () => { document.title = title; $("#print").innerHTML = ""; }, { once: true });
  window.print();
}

// ------------------------------------------------------------------ wiring
document.addEventListener("DOMContentLoaded", () => {
  fillSelects();
  const drop = $("#drop");
  ["dragenter", "dragover"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, () => drop.classList.remove("over")));
  // dropping anywhere on the page counts, so a near miss does not open the file in the tab
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    const items = [...(e.dataTransfer.items || [])].map((i) => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
    const files = [...(e.dataTransfer.files || [])];
    const name = files.length === 1 ? files[0].name.replace(/\.zip$/i, "") : "project";
    if (items.length) take(fromEntries(items), name); else if (files.length) take(fromFileList(files), name);
  });
  drop.addEventListener("click", () => $("#pick-files").click());
  drop.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("#pick-files").click(); } });
  $("#pick-dir").addEventListener("change", (e) => { const l = [...e.target.files]; e.target.value = ""; if (l.length) take(fromFileList(l), "project"); });
  $("#pick-files").addEventListener("change", (e) => {
    const l = [...e.target.files]; e.target.value = "";
    if (l.length) take(fromFileList(l), l.length === 1 ? l[0].name.replace(/\.zip$/i, "") : "project");
  });
  $("#clear").addEventListener("click", () => { project = null; last = null; runId++; $("#convert").disabled = !booted; renderFiles(); render(); status(booted ? t("app.ready") : ""); });
  $("#convert").addEventListener("click", run);
  $("#from").addEventListener("change", () => { fillOutputs(); run(); });
  $("#to").addEventListener("change", () => { fillOutputs(); run(); });
  $("#output").addEventListener("change", run);
  $("#out").addEventListener("click", (e) => {
    if (e.target.closest("#dl-zip")) downloadZip();
    if (e.target.closest("#dl-pdf")) printReport();
    if (e.target.closest("#dl-md")) downloadMd();
    if (e.target.closest("#dl-kit")) downloadKit();
    if (e.target.closest("#open-ws")) $("#ws-btn").click();
  });
  window.SP.onLang(() => { fillOutputs(); if (last) run(); else render(); });
  // history entries belong to the converter: open them there
  ws.init({ restore: (r) => {
    localStorage.setItem("sp.sql", r.sql);
    location.href = `app.html?from=${encodeURIComponent(r.from)}&to=${encodeURIComponent(r.to)}`;
  } });
  ws.account.onChange(() => { if (last) render(); });
  status(t("app.loading"));
  call({ type: "boot" }).then((r) => {
    if (r.ok) { booted = true; $("#convert").disabled = false; status(t("app.ready")); }
    else status(t("app.failed") + r.error, true);
  });
  if (new URLSearchParams(location.search).get("demo") === "northbay") loadDemo();
  render();
});

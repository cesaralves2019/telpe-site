// The demo page: reads demo/proof.json (written by demo/prove.py on real PostgreSQL and Spark) and
// shows, view by view, what a plain conversion and Shiftproof each gave.
import { DIALECTS } from "./routes.js?b=20261222f";
const $ = (s) => document.querySelector(s);
const t = (k, v) => window.SP.t(k, v);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let proof = null, corpus = null;


function cell(r, v, mine) {
  if (!r || !r.status) return `<span class="d-st na">${esc(t("d.na"))}</span>`;
  if (r.status === "matched") return `<span class="d-st ok">✓ ${esc(t("d.same"))}</span>`;
  const warned = mine && (v.findings || []).some((f) => f.level === "warning" || f.level === "error");
  const what = r.status === "failed" ? esc(t("d.failed")) : esc(t("d.differ"));
  let h = `<span class="d-st ${warned ? "warn" : "bad"}">${warned ? "⚑ " + esc(t("d.warned")) : "✗ " + what}</span>`;
  if (r.differ && r.differ.length) {
    h += `<ul class="d-diff">${r.differ.slice(0, 3).map((d) => `<li><code>${esc(d.metric)}</code> PostgreSQL ${esc(fmt(d.postgres))} · Spark ${esc(fmt(d.spark))}</li>`).join("")}</ul>`;
  } else if (r.detail || r.error) {
    h += `<p class="d-err">${esc(r.detail || r.error)}</p>`;
  }
  return h;
}
function fmt(x) {
  const n = Number(x);
  if (x === "None" || x === "null") return "NULL";
  return Number.isFinite(n) && String(x).length > 12 ? String(Math.round(n * 1e4) / 1e4) : String(x);
}

function render() {
  if (!proof) return;
  const lang = window.SP.lang, s = proof.summary;
  $("#d-score").innerHTML = `
    <div class="d-col plain"><span class="d-lab">${esc(t("d.plain"))}</span><b>${s.plain_same}<small>/${s.views}</small></b><span>${esc(t("d.plainS"))}</span></div>
    <div class="d-col sp"><span class="d-lab">Shiftproof</span><b>${s.shiftproof_same}<small>/${s.views}</small></b><span>${esc(t("d.spS", { f: s.shiftproof_flagged, z: s.shiftproof_silent }))}</span></div>`;
  let h = `<table><thead><tr><th>${esc(t("d.view"))}</th><th>${esc(t("d.plain"))}</th><th>Shiftproof</th></tr></thead><tbody>`;
  for (const v of proof.views) {
    if (v.kind !== "view" && v.kind !== "table") {
      h += `<tr><td><code>${esc(v.file)}</code></td><td colspan="2"><span class="d-st na">${esc(t("d.manual"))}</span></td></tr>`;
      continue;
    }
    const notes = (v.findings || []).filter((f) => f.level !== "info");
    h += `<tr><td><code>${esc(v.file)}</code>
        ${notes.length ? `<ul class="d-notes">${notes.map((f) => `<li class="${esc(f.level)}">${esc(f[lang] || f.en)}</li>`).join("")}</ul>` : ""}
        <details><summary>${esc(t("d.sql"))}</summary><p class="d-lab">${esc(t("d.plain"))}</p><pre>${esc((v.plain || {}).sql)}</pre><p class="d-lab">Shiftproof</p><pre>${esc((v.shiftproof || {}).sql)}</pre></details></td>
      <td>${cell(v.plain, v, false)}</td><td>${cell(v.shiftproof, v, true)}</td></tr>`;
  }
  $("#d-table").innerHTML = h + "</tbody></table>";
  const when = new Date(proof.generated).toLocaleString(lang === "pt" ? "pt-BR" : "en-GB", { dateStyle: "long", timeStyle: "short" });
  const rows = Object.values(proof.rows).reduce((a, b) => a + b, 0);
  $("#d-meta").innerHTML = esc(t("d.meta", { w: when, s: proof.source.version.split(" ").slice(0, 2).join(" "), d: proof.target.version, r: rows.toLocaleString(), e: proof.engine })) +
    (proof.run ? ` <a href="${esc(proof.run)}" target="_blank" rel="noopener">${esc(t("d.runLink"))}</a>` : "");
}

// SQL that is not ours (corpus/run.py): the pass rate of each route, with every failure behind it
const whyText = (w) => window.SP.lang !== "pt" ? w : w
  .replace(/^column (\d+): (.*) on the old engine, (.*) on the new one$/, "coluna $1: $2 no banco antigo, $3 no novo")
  .replace(/^(\d+) rows on the old engine, (\d+) on the new one$/, "$1 linhas no banco antigo, $2 no novo");
function renderCorpus() {
  if (!corpus) return;
  const name = (k) => DIALECTS[k] || k;
  let h = `<table><thead><tr><th>${esc(t("d.cRoute"))}</th><th>${esc(t("d.cSame"))}</th><th>${esc(t("d.cRefused"))}</th><th>${esc(t("d.cWarned"))}</th><th>${esc(t("d.cSilent"))}</th></tr></thead><tbody>`;
  for (const r of corpus.routes) {
    const fails = r.failures.map((f) => `<li><code>${esc(f.id)}</code> <b class="c-${esc(f.outcome)}">${esc(t("d.c." + f.outcome))}</b> ${esc(whyText(f.why || ""))}${f.codes.length ? ` <small>${esc(f.codes.join(", "))}</small>` : ""}</li>`).join("");
    h += `<tr><td>${esc(name(r.from))} → ${esc(name(r.to))} <span class="level ${esc(r.level)}">${esc(t("lvl." + r.level))}</span>
        ${fails ? `<details><summary>${esc(t("d.cFails", { n: r.failures.length }))}</summary><ul class="c-fails">${fails}</ul></details>` : ""}</td>
      <td><b>${r.queries ? Math.floor(100 * r.same / r.queries) : 0}%</b> <small>${r.same}/${r.queries}</small></td><td>${r.refused}</td><td>${r.warned}</td><td>${r.silent}</td></tr>`;
  }
  $("#c-table").innerHTML = h + "</tbody></table>";
  const when = new Date(corpus.generated).toLocaleString(window.SP.lang === "pt" ? "pt-BR" : "en-GB", { dateStyle: "long", timeStyle: "short" });
  $("#c-meta").innerHTML = esc(t("d.cMeta", { w: when, n: corpus.corpus, e: corpus.engine })) + (corpus.run ? ` <a href="${esc(corpus.run)}" target="_blank" rel="noopener">${esc(t("d.runLink"))}</a>` : "");
}

fetch("corpus/results.json?b=" + Date.now()).then((r) => r.json()).then((j) => { corpus = j; renderCorpus(); })
  .catch(() => { $("#c-table").textContent = t("d.noProof"); });
window.SP.onLang(renderCorpus);
fetch("demo/proof.json?b=" + Date.now()).then((r) => r.json()).then((j) => { proof = j; render(); })
  .catch(() => { $("#d-table").textContent = t("d.noProof"); });
window.SP.onLang(render);

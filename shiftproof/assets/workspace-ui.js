// The workspace panel: local password, run history, encrypted backup, license.
import * as acct from "./account.js?b=20261217a";

const $ = (s, r = document) => r.querySelector(s);
const t = (k, v) => window.SP.t(k, v);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let onRestore = () => {}, msg = "", mode = null, pendingFile = null;

export function init({ restore }) {
  onRestore = restore;
  $("#ws-btn").addEventListener("click", () => { $("#ws").showModal(); render(); });
  $("#ws").addEventListener("click", (e) => { if (e.target.id === "ws") $("#ws").close(); });
  acct.onChange(() => { badge(); if ($("#ws").open) render(); });
  window.SP.onLang(() => { badge(); if ($("#ws").open) render(); });
  acct.refreshLicense().then(badge);
  if (new URLSearchParams(location.search).has("workspace")) { $("#ws").showModal(); render(); }
}

function badge() {
  const s = acct.state();
  $("#ws-btn").innerHTML = `${esc(t("ws.btn"))}${s.pro && !s.playground ? ' <span class="badge">Pro</span>' : ""}`;
}

function when(ts) { return new Date(ts).toLocaleString(window.SP.lang === "pt" ? "pt-BR" : "en-GB", { dateStyle: "short", timeStyle: "short" }); }

async function render() {
  const s = acct.state(), has = await acct.exists(), box = $("#ws-body");
  let h = `<header class="ws-head"><h2>${esc(t("ws.title"))}</h2><button class="btn ghost small" data-a="close">✕</button></header>`;
  h += `<p class="small">${esc(t("ws.intro"))}</p>`;
  if (msg) h += `<p class="ws-msg">${esc(msg)}</p>`;

  // license
  const L = s.license;
  if (!s.playground) h += `<section><h3>${esc(t("ws.licTitle"))}</h3>`;
  if (s.playground) { /* playground: no licence section at all */ }
  else if (L && L.ok) {
    h += `<p><span class="badge">Pro</span> ${esc(L.exp ? t("ws.licUntil", { d: new Date(L.exp * 1000).toLocaleDateString() }) : t("ws.licLifetime"))}</p>
          <button class="btn ghost small" data-a="lic-clear">${esc(t("ws.licRemove"))}</button>`;
  } else {
    if (L && L.expired) h += `<p class="ws-msg">${esc(t("ws.licExpired"))}</p>`;
    else if (L && L.reason) {
      // a good key without a seat on this device (or the license server out of reach)
      const info = L.info || {};
      h += `<p class="ws-msg">${esc(t("ws.licBad." + L.reason, { n: info.seats || 2 }))}</p>`;
      if (L.reason === "seats" && info.moves_left > 0) {
        h += `<p class="small">${esc(t("ws.licMoveHelp", { n: info.moves_left }))}</p>
              <p><button class="btn primary small" data-a="lic-move">${esc(t("ws.licMove"))}</button></p>`;
      }
      if (L.reason === "offline") h += `<p><button class="btn ghost small" data-a="lic-retry">${esc(t("ws.licRetry"))}</button></p>`;
    }
    h += `<p class="small">${esc(t("ws.licFree"))}</p>
          <div class="ws-row"><input id="ws-lic" placeholder="${esc(t("ws.licPh"))}" spellcheck="false" autocomplete="off"><button class="btn ghost small" data-a="lic-set">${esc(t("ws.licAdd"))}</button></div>
          <p class="small">${acct.CHECKOUT_URL ? `<a href="index.html#pricing">${esc(t("ws.buy"))}</a>` : `<a href="${esc(window.SP.WAITLIST)}" target="_blank" rel="noopener">${esc(t("ws.soon"))}</a>`}</p>`;
  }
  if (!s.playground) h += `</section>`;

  // workspace
  h += `<section><h3>${esc(t("ws.histTitle"))}</h3>`;
  if (!has) {
    h += `<p class="small">${esc(t("ws.createP"))}</p>
          <div class="ws-row"><input id="ws-pw" type="password" autocomplete="new-password" placeholder="${esc(t("ws.pwNew"))}"><button class="btn primary small" data-a="create">${esc(t("ws.create"))}</button></div>
          <p class="small">${esc(t("ws.noReset"))}</p>
          <p class="small"><label class="btn ghost small" for="ws-file">${esc(t("ws.import"))}</label></p>`;
  } else if (!s.unlocked) {
    h += `<div class="ws-row"><input id="ws-pw" type="password" autocomplete="current-password" placeholder="${esc(t("ws.pw"))}"><button class="btn primary small" data-a="unlock">${esc(t("ws.unlock"))}</button></div>
          <p class="small"><button class="linkish" data-a="wipe">${esc(t("ws.forgot"))}</button></p>`;
  } else {
    h += s.runs.length
      ? `<ul class="ws-runs">${s.runs.map((r) => `<li><button class="linkish" data-a="open" data-id="${r.id}"><b>${esc(r.fromName)} → ${esc(r.toName)}</b> <span>${esc(t("out." + r.output))}</span></button>
          <span class="meta">${esc(when(r.ts))} · ${esc(t("ws.stmts", { n: r.n }))}${r.counts && r.counts.error ? " · " + esc(t("app.cnt.error", { n: r.counts.error })) : ""}</span>
          <button class="linkish del" data-a="del" data-id="${r.id}" aria-label="delete">✕</button></li>`).join("")}</ul>`
      : `<p class="small">${esc(t("ws.empty"))}</p>`;
    h += `<div class="ws-row"><button class="btn ghost small" data-a="export">${esc(t("ws.export"))}</button>
          <label class="btn ghost small" for="ws-file">${esc(t("ws.import"))}</label>
          <button class="btn ghost small" data-a="lock">${esc(t("ws.lock"))}</button>
          <button class="btn ghost small danger" data-a="wipe">${esc(t("ws.wipe"))}</button></div>`;
  }
  if (mode === "wipe") {
    h += `<div class="ws-confirm"><p>${esc(t("ws.wipeConfirm", { w: t("ws.wipeWord") }))}</p>
          <div class="ws-row"><input id="ws-wipe" autocomplete="off"><button class="btn small danger" data-a="wipe-go">${esc(t("ws.wipe"))}</button><button class="btn ghost small" data-a="cancel">${esc(t("ws.cancel"))}</button></div></div>`;
  }
  if (mode === "import") {
    h += `<div class="ws-confirm"><p>${esc(t("ws.importPw"))}</p>
          <div class="ws-row"><input id="ws-imp" type="password" autocomplete="off"><button class="btn primary small" data-a="import-go">${esc(t("ws.import"))}</button><button class="btn ghost small" data-a="cancel">${esc(t("ws.cancel"))}</button></div></div>`;
  }
  h += `<input type="file" id="ws-file" accept=".json,application/json" hidden></section>`;
  box.innerHTML = h;
  const pw = $("#ws-pw", box);
  if (pw) pw.addEventListener("keydown", (e) => { if (e.key === "Enter") act(has ? "unlock" : "create"); });
  $("#ws-file", box).addEventListener("change", importFile);
}

async function act(a, id) {
  msg = "";
  try {
    if (a === "close") return $("#ws").close();
    if (a === "create") await acct.create($("#ws-pw").value);
    if (a === "unlock") await acct.unlock($("#ws-pw").value);
    if (a === "lock") acct.lock();
    if (a === "cancel") mode = null;
    if (a === "wipe") mode = "wipe";
    if (a === "wipe-go") {
      // permanent and there is no copy anywhere else, so the user types the word
      if (($("#ws-wipe").value || "").trim().toUpperCase() !== t("ws.wipeWord").toUpperCase()) { msg = t("ws.wipeNo"); return render(); }
      await acct.wipe(); mode = null; msg = t("ws.wiped");
    }
    if (a === "import-go") {
      await acct.importBackup(await pendingFile.text(), $("#ws-imp").value || "");
      mode = null; pendingFile = null; msg = t("ws.imported");
    }
    if (a === "del") await acct.removeRun(id);
    if (a === "open") { const r = acct.state().runs.find((x) => x.id === id); if (r) { $("#ws").close(); onRestore(r); } return; }
    if (a === "export") {
      const blob = new Blob([await acct.exportBackup()], { type: "application/json" });
      const el = document.createElement("a");
      el.href = URL.createObjectURL(blob); el.download = `shiftproof-backup-${new Date().toISOString().slice(0, 10)}.json`; el.click();
      setTimeout(() => URL.revokeObjectURL(el.href), 1500);
    }
    if (a === "lic-set") {
      const r = await acct.setLicense($("#ws-lic").value);
      msg = r.ok ? t("ws.licOk") : (acct.state().license ? "" : t("ws.licBad." + r.reason));
    }
    if (a === "lic-move") { const r = await acct.moveHere(); msg = r.ok ? t("ws.licOk") : ""; }
    if (a === "lic-retry") { const r = await acct.refreshLicense(); msg = r && r.ok ? t("ws.licOk") : ""; }
    if (a === "lic-clear") await acct.clearLicense();
  } catch (e) {
    msg = t("ws.err." + (e.message || "x"));
  }
  render();
}
function importFile(e) {
  pendingFile = e.target.files[0] || null;
  if (pendingFile) { mode = "import"; msg = ""; render(); }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("#ws [data-a]");
  if (b) act(b.dataset.a, b.dataset.id);
});

export const account = acct;

// Writes the English texts of assets/i18n.js into the pages, so that the main text is there without JavaScript.
//   node shiftproof/tools/fill_html.mjs
import fs from "node:fs";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const ROOT = fileURLToPath(new URL("..", import.meta.url));
const PAGES = ["index.html", "app.html", "project.html", "bi.html", "demo.html", "privacy.html", "thanks.html"];
const read = (f) => fs.readFileSync(ROOT + f, "utf8");
const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function texts() {
  const window = {};
  const ctx = vm.createContext({
    window, location: { search: "" }, URLSearchParams, localStorage: { getItem: () => null, setItem() {} },
    document: { documentElement: { classList: { add() {} } }, addEventListener() {} },
  });
  vm.runInContext(read("assets/i18n.js"), ctx);
  ctx.SP = window.SP;
  vm.runInContext(read("assets/bi-i18n.js"), ctx);
  return window.SP.t;
}

function fill(html, t) {
  return html.replace(/(<(\w+)\b[^>]*\bdata-i18n(-html)?="([^"]+)"[^>]*>)([\s\S]*?)(<\/\2>)/g, (all, open, tag, markup, key, old, close) => {
    const s = t(key);
    return s === key ? all : open + (markup ? s : esc(s)) + close;
  });
}

// Pages whose text is not the one in i18n.js
export function stale() {
  const t = texts();
  return PAGES.filter((p) => fill(read(p), t) !== read(p));
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const t = texts();
  for (const p of stale()) { fs.writeFileSync(ROOT + p, fill(read(p), t)); console.log("filled " + p); }
}

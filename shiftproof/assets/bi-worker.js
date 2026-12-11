// Runs the Shiftproof BI engine (Python, via Pyodide) off the main thread. It needs the Python
// standard library only, so it starts faster than the SQL converter's worker.
const PYODIDE = "https://cdn.jsdelivr.net/npm/pyodide@314.0.8/";
const ENGINE = new URL("../engine/", self.location.href).href;
const BUILD = new URL(self.location.href).searchParams.get("b") || "0";
const MODULES = ["biformula.py", "biread.py", "biwrite.py", "bi.py"];

let ready = null;
async function boot() {
  const { loadPyodide } = await import(PYODIDE + "pyodide.mjs");
  const py = await loadPyodide({ indexURL: PYODIDE });
  const src = await Promise.all(MODULES.map((m) => fetch(ENGINE + m + "?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); })));
  MODULES.forEach((m, i) => py.FS.writeFile("/home/pyodide/" + m, src[i]));
  py.runPython("import sys; sys.path.insert(0, '/home/pyodide')");
  const mod = py.pyimport("bi");
  return { convert: mod.convert_bi, compare: mod.compare_exports };
}

self.onmessage = async (e) => {
  const { id, type, files, options } = e.data;
  let eng;
  try {
    if (!ready) ready = boot();
    eng = await ready;
  } catch (err) {
    ready = null;
    return self.postMessage({ id, ok: false, boot: true, error: String((err && err.message) || err).slice(0, 400) });
  }
  try {
    if (type === "boot") return self.postMessage({ id, ok: true });
    const t0 = performance.now();
    const out = type === "compare"
      ? eng.compare(e.data.a || "", e.data.b || "", JSON.stringify(options || {}))
      : eng.convert(JSON.stringify(files || []), JSON.stringify(options || {}));
    self.postMessage({ id, ok: true, result: JSON.parse(out), ms: Math.round(performance.now() - t0) });
  } catch (err) {
    // a file the engine cannot read is the user's news, not a crash: the last line of the Python error says why
    const lines = String((err && err.message) || err).trim().split("\n");
    self.postMessage({ id, ok: false, error: lines[lines.length - 1].replace(/^\w*Error:\s*/, "").slice(0, 500) });
  }
};

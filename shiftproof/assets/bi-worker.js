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
  return { py, convert: mod.convert_bi, compare: mod.compare_exports };
}

// When the database moves too, custom SQL goes through the SQL engine (sqlglot + shiftproof.py),
// loaded the first time someone picks a new database, so a plain conversion stays light.
let sqlReady = null;
async function bootSql(py) {
  const [whl, src, sap] = await Promise.all([
    fetch(ENGINE + "sqlglot-30.40.0-py3-none-any.whl").then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.arrayBuffer(); }),
    fetch(ENGINE + "shiftproof.py?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); }),
    fetch(ENGINE + "sap.py?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); }),
  ]);
  py.unpackArchive(new Uint8Array(whl), "wheel");
  py.FS.writeFile("/home/pyodide/shiftproof.py", src);
  py.FS.writeFile("/home/pyodide/sap.py", sap);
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
    if (options && options.database) {
      if (!sqlReady) sqlReady = bootSql(eng.py).catch((err) => { sqlReady = null; throw err; });
      await sqlReady;
    }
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

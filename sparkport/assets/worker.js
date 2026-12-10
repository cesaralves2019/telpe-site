// Runs the SparkPort engine (Python, via Pyodide) off the main thread.
const PYODIDE = "https://cdn.jsdelivr.net/npm/pyodide@314.0.8/";
const ENGINE = new URL("../engine/", self.location.href).href;
const WHEEL = "sqlglot-30.40.0-py3-none-any.whl";
const BUILD = new URL(self.location.href).searchParams.get("b") || "0";

let ready = null;
async function boot() {
  const { loadPyodide } = await import(PYODIDE + "pyodide.mjs");
  const py = await loadPyodide({ indexURL: PYODIDE });
  const [whl, src] = await Promise.all([
    fetch(ENGINE + WHEEL).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.arrayBuffer(); }),
    fetch(ENGINE + "sparkport.py?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); }),
  ]);
  py.unpackArchive(new Uint8Array(whl), "wheel");
  py.FS.writeFile("/home/pyodide/sparkport.py", src);
  py.runPython("import sys; sys.path.insert(0, '/home/pyodide')");
  return py.pyimport("sparkport").convert;
}

self.onmessage = async (e) => {
  const { id, type, sql, options } = e.data;
  try {
    if (!ready) ready = boot();
    const convert = await ready;
    if (type === "boot") return self.postMessage({ id, ok: true });
    const t0 = performance.now();
    const out = convert(sql, JSON.stringify(options || {}));
    self.postMessage({ id, ok: true, result: JSON.parse(out), ms: Math.round(performance.now() - t0) });
  } catch (err) {
    ready = null;
    self.postMessage({ id, ok: false, error: String((err && err.message) || err).slice(0, 400) });
  }
};

// Runs the Shiftproof engine (Python, via Pyodide) off the main thread.
const PYODIDE = "https://cdn.jsdelivr.net/npm/pyodide@314.0.8/";
const ENGINE = new URL("../engine/", self.location.href).href;
const WHEEL = "sqlglot-30.40.0-py3-none-any.whl";
const BUILD = new URL(self.location.href).searchParams.get("b") || "0";

let ready = null;
async function boot() {
  const { loadPyodide } = await import(PYODIDE + "pyodide.mjs");
  const py = await loadPyodide({ indexURL: PYODIDE });
  const text = (name) => fetch(ENGINE + name + "?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); });
  // the last look at each converted statement: what the target would refuse
  const CHECK = ["check.py", "prepare.py", "functions.json"];
  const [whl, src, sap, dfm, ...checks] = await Promise.all([
    fetch(ENGINE + WHEEL).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.arrayBuffer(); }),
    fetch(ENGINE + "shiftproof.py?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); }),
    // SAP ABAP (ABAP SQL, CDS, AMDP, BW routines), imported by shiftproof.py when the source or target is ABAP
    fetch(ENGINE + "sap.py?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); }),
    // Spark SQL -> PySpark DataFrame API, imported by shiftproof.py when the target is PySpark
    fetch(ENGINE + "dataframe.py?b=" + BUILD).then((r) => { if (!r.ok) throw new Error("engine " + r.status); return r.text(); }),
    ...CHECK.map(text),
  ]);
  py.unpackArchive(new Uint8Array(whl), "wheel");
  py.FS.writeFile("/home/pyodide/shiftproof.py", src);
  py.FS.writeFile("/home/pyodide/sap.py", sap);
  py.FS.writeFile("/home/pyodide/dataframe.py", dfm);
  CHECK.forEach((name, i) => py.FS.writeFile("/home/pyodide/" + name, checks[i]));
  py.runPython("import sys; sys.path.insert(0, '/home/pyodide')");
  const mod = py.pyimport("shiftproof");
  return { convert: mod.convert, report: mod.report_markdown, project: mod.convert_project, kit: mod.copy_kit };
}

self.onmessage = async (e) => {
  const { id, type, sql, options, files } = e.data;
  try {
    if (!ready) ready = boot();
    const eng = await ready;
    if (type === "boot") return self.postMessage({ id, ok: true });
    const t0 = performance.now();
    if (type === "kit") {
      // the data copy kit for the tables a project reads (sent as files)
      return self.postMessage({ id, ok: true, result: JSON.parse(eng.kit(JSON.stringify(e.data.tables || []), JSON.stringify(options || {}))) });
    }
    if (type === "project") {
      // a whole folder or .zip: every file converted, deliverables over all of them
      const res = eng.project(JSON.stringify(files || []), JSON.stringify(options || {}));
      return self.postMessage({ id, ok: true, result: JSON.parse(res), ms: Math.round(performance.now() - t0) });
    }
    const out = eng.convert(sql, JSON.stringify(options || {}));
    const ms = Math.round(performance.now() - t0);
    // The Markdown report in both languages, for "Copy as Markdown" (pull requests, tickets).
    const md = { en: eng.report(out, "en"), pt: eng.report(out, "pt") };
    self.postMessage({ id, ok: true, result: JSON.parse(out), md, ms });
  } catch (err) {
    ready = null;
    self.postMessage({ id, ok: false, error: String((err && err.message) || err).slice(0, 400) });
  }
};

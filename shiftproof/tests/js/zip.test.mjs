// The zip reader and writer used by the project page.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { writeZip, readZip, decodeText } from "../../assets/zip.js";

const fixture = () => new Blob([readFileSync(new URL("./fixtures/project.zip", import.meta.url))]);

test("reads a deflated zip made by another tool, names in UTF-8, text in Latin-1", async () => {
  const files = await readZip(fixture());
  const byPath = Object.fromEntries(files.map((f) => [f.path, decodeText(f.bytes)]));
  assert.deepEqual(Object.keys(byPath).sort(), ["repo/README.md", "repo/views/a.sql", "repo/views/ção.sql"]);
  assert.equal(byPath["repo/views/a.sql"], "SELECT 1 AS x;\n".repeat(200));
  assert.equal(byPath["repo/views/ção.sql"], "-- relatório\nSELECT 2");
});

test("keep filters before decompressing, and the limits hold", async () => {
  const sql = await readZip(fixture(), { keep: (p) => p.endsWith(".sql") });
  assert.equal(sql.length, 2);
  await assert.rejects(readZip(fixture(), { maxFiles: 1 }), /too many files/);
  await assert.rejects(readZip(fixture(), { maxBytes: 100 }), /too large/);
});

test("what the writer writes, the reader reads back", async () => {
  const blob = writeZip([{ path: "a/b.sql", content: "SELECT 'é'" }, { path: "c.md", content: "# x" }]);
  const back = await readZip(blob);
  assert.deepEqual(back.map((f) => [f.path, decodeText(f.bytes)]), [["a/b.sql", "SELECT 'é'"], ["c.md", "# x"]]);
});

test("not a zip", async () => {
  await assert.rejects(readZip(new Blob(["hello"])), /not a zip/);
});

test("entries carry today's date, so Windows does not show 1899", async () => {
  const dv = new DataView(await writeZip([{ path: "a.txt", content: "x" }]).arrayBuffer());
  assert.equal((dv.getUint16(12, true) >> 9) + 1980, new Date().getFullYear());
});

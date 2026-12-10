// The license Worker (license/worker.js) on a local port with an in-memory KV, for tests.
//   node license-server.mjs <port> <private.pem> <public-base64> [SEATS=2 MOVES=2 ...]
// Prints "ready" when it listens.
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import worker from "../../license/worker.js";

export function memoryKV() {
  const m = new Map();
  return { get: async (k) => (m.has(k) ? m.get(k) : null), put: async (k, v) => { m.set(k, v); }, _m: m };
}

export function serve(port, env) {
  return new Promise((resolve) => {
    const srv = createServer(async (req, res) => {
      const chunks = [];
      for await (const c of req) chunks.push(c);
      const body = Buffer.concat(chunks);
      const r = await worker.fetch(new Request(`http://127.0.0.1:${port}${req.url}`, {
        method: req.method, headers: req.headers, body: ["GET", "HEAD", "OPTIONS"].includes(req.method) ? undefined : body,
      }), env);
      res.writeHead(r.status, Object.fromEntries(r.headers));
      res.end(Buffer.from(await r.arrayBuffer()));
    });
    srv.listen(port, "127.0.0.1", () => resolve(srv));
  });
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const [port, pem, pub, ...vars] = process.argv.slice(2);
  const env = { LICENSES: memoryKV(), LICENSE_PRIVATE_KEY: readFileSync(pem, "utf8"), LICENSE_PUBLIC_KEY: pub, ALLOWED_ORIGIN: "*" };
  for (const v of vars) { const [k, x] = v.split("="); env[k] = x; }
  await serve(Number(port), env);
  console.log("ready");
}

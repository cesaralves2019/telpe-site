// node --test shiftproof/tests/js  — license and workspace crypto, as the browser runs them.
import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { verifyLicense, deriveKey, seal, open, LICENSE_PUBLIC_KEY } from "../../assets/account.js";
import { issue, rawPublicKey, check } from "../../license/issue.mjs";
import { makeToken } from "../../license/worker.js";

const { publicKey, privateKey } = generateKeyPairSync("ed25519");
const pub = rawPublicKey(publicKey);
const pem = privateKey.export({ format: "pem", type: "pkcs8" });

test("a token from issue.mjs verifies in the browser code", async () => {
  const r = await verifyLicense(issue(pem, { days: 35, sub: "cus_1" }), pub);
  assert.equal(r.ok, true);
  assert.equal(r.claims.plan, "pro");
  assert.equal(r.claims.sub, "cus_1");
});

test("a token from the Stripe worker verifies too", async () => {
  const now = Math.floor(Date.now() / 1000);
  const t = await makeToken(pem, { sub: "cus_2", iat: now, exp: 0 });
  assert.equal((await verifyLicense(t, pub)).ok, true);
  assert.deepEqual(check(pub, t).sub, "cus_2");
});

test("tampered, foreign, expired and garbage tokens are refused", async () => {
  const t = issue(pem, { days: 1 });
  const [p, s] = t.split(".");
  const forged = Buffer.from(JSON.stringify({ v: 1, plan: "pro", sub: "x", iat: 0, exp: 0 })).toString("base64url") + "." + s;
  assert.equal((await verifyLicense(forged, pub)).reason, "signature");
  assert.equal((await verifyLicense(t, LICENSE_PUBLIC_KEY)).reason, "signature");
  assert.equal((await verifyLicense(t, pub, Date.now() / 1000 + 3 * 86400)).reason, "expired");
  assert.equal((await verifyLicense("hello", pub)).ok, false);
  assert.equal((await verifyLicense("", pub)).ok, false);
  assert.equal((await verifyLicense(issue(pem, { lifetime: true }), pub, 4e9)).ok, true);
});

test("the production public key is a real Ed25519 key", async () => {
  assert.equal(Buffer.from(LICENSE_PUBLIC_KEY, "base64").length, 32);
});

test("workspace boxes open only with the right password", async () => {
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const k = await deriveKey("correct horse", salt, 1000);
  const box = await seal(k, [{ sql: "SELECT 1", from: "athena" }]);
  assert.deepEqual(await open(await deriveKey("correct horse", salt, 1000), box), [{ sql: "SELECT 1", from: "athena" }]);
  await assert.rejects(open(await deriveKey("wrong horse", salt, 1000), box));
  assert.ok(!box.ct.includes("SELECT"));
});

// The license server: seats per key, moves, release, revocation, activations the clients accept.
import { test } from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import worker, { makeToken } from "../../license/worker.js";
import { issue, rawPublicKey } from "../../license/issue.mjs";
import { memoryKV } from "./license-server.mjs";
import { verifyActivation, keyId, verifyLicense } from "../../assets/account.js";

const { publicKey, privateKey } = generateKeyPairSync("ed25519");
const PEM = privateKey.export({ format: "pem", type: "pkcs8" });
const PUB = rawPublicKey(publicKey);
const env = (extra = {}) => ({ LICENSES: memoryKV(), LICENSE_PRIVATE_KEY: PEM, LICENSE_PUBLIC_KEY: PUB, ...extra });
const dev = (n) => "device-" + String(n).padStart(12, "0");
async function call(e, path, body) {
  const r = await worker.fetch(new Request("https://lic.test" + path, { method: "POST", body: JSON.stringify(body) }), e);
  return { status: r.status, ...(await r.json()) };
}

test("a key works on its seats and not on one more device", async () => {
  const e = env(), key = issue(PEM, { days: 30 });
  assert.equal((await call(e, "/activate", { license: key, device: dev(1) })).status, 200);
  assert.equal((await call(e, "/activate", { license: key, device: dev(2) })).status, 200);
  const third = await call(e, "/activate", { license: key, device: dev(3) });
  assert.equal(third.status, 409);
  assert.equal(third.error, "seats");
  assert.equal(third.devices.length, 2);
  assert.ok(!JSON.stringify(third).includes(dev(1)), "never shows another device's id");
  // the same device again is fine, as many times as it wants
  for (let i = 0; i < 5; i++) assert.equal((await call(e, "/activate", { license: key, device: dev(1) })).status, 200);
});

test("seats come from the key, then from SEATS", async () => {
  const e = env({ SEATS: "1" });
  const one = issue(PEM, { days: 30 }), three = issue(PEM, { days: 30, seats: 3 });
  assert.equal((await call(e, "/activate", { license: one, device: dev(1) })).status, 200);
  assert.equal((await call(e, "/activate", { license: one, device: dev(2) })).status, 409);
  for (let i = 1; i <= 3; i++) assert.equal((await call(e, "/activate", { license: three, device: dev(i) })).status, 200);
  assert.equal((await call(e, "/activate", { license: three, device: dev(4) })).status, 409);
});

test("a full key can move to a new device a few times a month", async () => {
  const e = env({ SEATS: "1", MOVES: "2" }), key = issue(PEM, { days: 30 });
  await call(e, "/activate", { license: key, device: dev(1) });
  assert.equal((await call(e, "/activate", { license: key, device: dev(2), move: true })).status, 200);
  assert.equal((await call(e, "/activate", { license: key, device: dev(1) })).status, 409, "the old device lost its seat");
  assert.equal((await call(e, "/activate", { license: key, device: dev(3), move: true })).status, 200);
  const no = await call(e, "/activate", { license: key, device: dev(4), move: true });
  assert.equal(no.status, 409);
  assert.equal(no.moves_left, 0);
});

test("release frees the seat of the device that asks", async () => {
  const e = env({ SEATS: "1" }), key = issue(PEM, { days: 30 });
  await call(e, "/activate", { license: key, device: dev(1) });
  assert.equal((await call(e, "/release", { license: key, device: dev(9) })).released, 0);
  assert.equal((await call(e, "/release", { license: key, device: dev(1) })).released, 1);
  assert.equal((await call(e, "/activate", { license: key, device: dev(2) })).status, 200);
});

test("bad, expired, foreign and revoked keys get no seat", async () => {
  const e = env(), key = issue(PEM, { days: 30 });
  const other = generateKeyPairSync("ed25519").privateKey.export({ format: "pem", type: "pkcs8" });
  assert.equal((await call(e, "/activate", { license: issue(other, { days: 30 }), device: dev(1) })).error, "signature");
  assert.equal((await call(e, "/activate", { license: issue(PEM, { days: 1, now: Date.now() - 5 * 86400e3 }), device: dev(1) })).error, "expired");
  assert.equal((await call(e, "/activate", { license: "x.y", device: dev(1) })).error, "signature");
  assert.equal((await call(e, "/activate", { license: key, device: "short" })).error, "device");
  const a = await call(e, "/activate", { license: key, device: dev(1) });
  assert.equal((await call(e, "/activate", { license: a.activation, device: dev(1) })).error, "format", "an activation is not a key");
  const [p] = key.split(".");
  await e.LICENSES.put("revoked:" + JSON.parse(Buffer.from(p, "base64url")).jti, "1");
  assert.equal((await call(e, "/activate", { license: key, device: dev(1) })).error, "revoked");
});

test("the activation is for this key, this device, a few days, and never past the key", async () => {
  const e = env(), key = issue(PEM, { days: 30 });
  const claims = (await verifyLicense(key, PUB)).claims;
  const id = await keyId(key, claims);
  const a = await call(e, "/activate", { license: key, device: dev(1) });
  const c = await verifyActivation(a.activation, id, dev(1), PUB);
  assert.ok(c && c.exp - Date.now() / 1000 < 3.1 * 86400);
  assert.equal(await verifyActivation(a.activation, id, dev(2), PUB), false);
  assert.equal(await verifyActivation(a.activation, "other-key-id", dev(1), PUB), false);
  const short = issue(PEM, { days: 1 });
  const s = await call(e, "/activate", { license: short, device: dev(1) });
  assert.ok(s.exp <= (await verifyLicense(short, PUB)).claims.exp);
});

test("keys issued before jti are counted by their hash", async () => {
  const e = env({ SEATS: "1" });
  const { createPrivateKey, sign } = await import("node:crypto");
  const payload = Buffer.from(JSON.stringify({ v: 1, plan: "pro", sub: "old", iat: 1, exp: 0 })).toString("base64url");
  const old = payload + "." + sign(null, Buffer.from(payload), createPrivateKey(PEM)).toString("base64url");
  assert.equal((await call(e, "/activate", { license: old, device: dev(1) })).status, 200);
  assert.equal((await call(e, "/activate", { license: old, device: dev(2) })).status, 409);
  assert.match(await keyId(old, { v: 1 }), /^h[0-9a-f]{24}$/);
});

// ---- payments: the migration pass runs 90 days; a subscription key is renewed while Stripe says it is paid
function stripe(handlers) {
  const real = globalThis.fetch;
  globalThis.fetch = async (url) => {
    for (const [re, body] of handlers) if (re.test(String(url))) return new Response(JSON.stringify(body()), { status: 200 });
    return new Response("{}", { status: 404 });
  };
  return () => { globalThis.fetch = real; };
}
const claimOf = async (e, id) => {
  const r = await worker.fetch(new Request("https://lic.test/claim?session_id=" + id), e);
  return { status: r.status, ...(await r.json()) };
};

test("a one-off payment (the migration pass) gives a key for 90 days, not a lifetime one", async () => {
  const done = stripe([[/checkout\/sessions/, () => ({ payment_status: "paid", mode: "payment", customer: "cus_1" })]]);
  try {
    const e = env({ STRIPE_SECRET_KEY: "sk_test_x" });
    const now = Date.now() / 1000;
    const c = await claimOf(e, "cs_test_pass123");
    assert.equal(c.status, 200);
    const claims = (await verifyLicense(c.license, PUB)).claims;
    assert.ok(claims.exp > now + 89 * 86400 && claims.exp < now + 91 * 86400, "90 days");
    assert.equal(claims.sid, undefined);
  } finally { done(); }
});

test("a subscription key is renewed by /activate while the subscription is active, and not after", async () => {
  const now = Math.floor(Date.now() / 1000);
  let status = "active", end = now + 20 * 86400;
  const done = stripe([
    [/checkout\/sessions/, () => ({ payment_status: "paid", mode: "subscription", customer: "cus_2",
                                    subscription: { id: "sub_9", items: { data: [{ current_period_end: now + 2 * 86400 }] } } })],
    [/subscriptions\/sub_9/, () => ({ id: "sub_9", status, items: { data: [{ current_period_end: end }] } })],
  ]);
  try {
    const e = env({ STRIPE_SECRET_KEY: "sk_test_x", LICENSE_DAYS: "0" });
    const c = await claimOf(e, "cs_test_sub456");
    const first = (await verifyLicense(c.license, PUB)).claims;
    assert.equal(first.sid, "sub_9");
    const a = await call(e, "/activate", { license: c.license, device: dev(1) });
    assert.equal(a.status, 200);
    assert.ok(a.license, "a renewed key comes back");
    const renewed = (await verifyLicense(a.license, PUB)).claims;
    assert.ok(renewed.exp > first.exp && renewed.exp >= end);
    assert.equal(renewed.jti, first.jti, "same key id: same seats");
    // an expired copy of the key is renewed too, while it is paid
    const expired = await makeToken(PEM, { sub: "cus_2", sid: "sub_9", jti: first.jti, iat: now - 40 * 86400, exp: now - 86400 });
    const x = await call(e, "/activate", { license: expired, device: dev(1) });
    assert.equal(x.status, 200);
    assert.ok((await verifyLicense(x.license, PUB)).ok);
    // a plain expired key (no subscription) is still refused
    assert.equal((await call(e, "/activate", { license: issue(PEM, { days: -1 }), device: dev(2) })).status, 403);
    // cancelled: no renewal once the cached answer is old
    status = "canceled";
    e.LICENSES._m.delete("sub:sub_9");
    const b = await call(e, "/activate", { license: c.license, device: dev(1) });
    assert.equal(b.license, undefined);
  } finally { done(); }
});

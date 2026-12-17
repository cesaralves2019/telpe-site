// Shiftproof workspace and license, entirely in the browser.
//
// There is no server and no account database. The "workspace" is a password that encrypts the
// run history on this device (PBKDF2 + AES-GCM, Web Crypto); nobody else, Telpe AI included, can
// read it. The license is a token signed with Telpe AI's private key and checked here with the
// public key below: paying unlocks Pro without any of the user's SQL leaving the browser.

// Public half of the license signing key (Ed25519, raw, base64). The private half never goes in
// this repository; it lives with whoever issues licenses (license/worker.js or license/issue.mjs).
export const LICENSE_PUBLIC_KEY = "L5orDFyg9eBvAdDODMknHzL3Hu7aB8CJJuZ6/d4NOtU=";
// Filled in when payments go live: the three Stripe Payment Links. Empty: the pages show the
// waitlist instead of a checkout. The pricing section, the workspace and the Pro notes use these.
export const CHECKOUT = { pass: "", pro_month: "", pro_year: "" };
export const CHECKOUT_URL = CHECKOUT.pass || CHECKOUT.pro_month;
export const CLAIM_URL = "";
// The license server (license/worker.js). Set by .github/workflows/shiftproof-license.yml when it
// deploys. Empty: keys are checked offline only. Set: each key works on a limited number of devices.
export const ACTIVATE_URL = "";

// Nomes internos ficaram do nome antigo (SQLParity) para não perder espaços de trabalho já criados.
const DB_NAME = "sqlparity", STORE = "kv", ITER = 310000, MAX_RUNS = 200;
const enc = new TextEncoder(), dec = new TextDecoder();

export const b64 = {
  to: (u8) => btoa(String.fromCharCode(...new Uint8Array(u8))),
  from: (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0)),
  urlTo: (u8) => b64.to(u8).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""),
  urlFrom: (s) => b64.from(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)),
};

// ------------------------------------------------------------------ crypto (pure, testable in Node)

export async function deriveKey(password, salt, iterations = ITER) {
  const base = await crypto.subtle.importKey("raw", enc.encode(password), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", salt, iterations, hash: "SHA-256" }, base,
    { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]);
}
export async function seal(key, obj) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, enc.encode(JSON.stringify(obj)));
  return { iv: b64.to(iv), ct: b64.to(ct) };
}
export async function open(key, box) {
  const pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv: b64.from(box.iv) }, key, b64.from(box.ct));
  return JSON.parse(dec.decode(pt));
}

// A license is "<payload>.<signature>", both base64url; payload is JSON
// {v:1, plan:"pro", sub:"<customer reference>", iat, exp} with exp = 0 for a lifetime license.
export async function verifyLicense(token, publicKeyB64 = LICENSE_PUBLIC_KEY, now = Date.now() / 1000) {
  try {
    const [p, s] = String(token || "").trim().split(".");
    if (!p || !s) return { ok: false, reason: "format" };
    const key = await crypto.subtle.importKey("raw", b64.from(publicKeyB64), { name: "Ed25519" }, false, ["verify"]);
    const good = await crypto.subtle.verify({ name: "Ed25519" }, key, b64.urlFrom(s), enc.encode(p));
    if (!good) return { ok: false, reason: "signature" };
    const claims = JSON.parse(dec.decode(b64.urlFrom(p)));
    if (claims.v !== 1 || !claims.plan || claims.typ) return { ok: false, reason: "format" };
    if (claims.exp && claims.exp < now) return { ok: false, reason: "expired", claims };
    return { ok: true, claims };
  } catch (e) {
    // very old browsers have no Ed25519 in Web Crypto
    return { ok: false, reason: /Ed25519|Unrecognized|not supported/i.test(String(e)) ? "browser" : "format" };
  }
}

// The key's id, as the license server counts it: its jti, or a hash of the token for older keys.
export async function keyId(token, claims) {
  if (claims && typeof claims.jti === "string" && /^[\w-]{8,64}$/.test(claims.jti)) return claims.jti;
  const h = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(String(token).trim())));
  return "h" + [...h.slice(0, 12)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// An activation is signed by the license server for one key on one device, for a few days.
export async function verifyActivation(act, id, device, publicKeyB64 = LICENSE_PUBLIC_KEY, now = Date.now() / 1000) {
  try {
    const [p, s] = String(act || "").split(".");
    if (!p || !s) return false;
    const key = await crypto.subtle.importKey("raw", b64.from(publicKeyB64), { name: "Ed25519" }, false, ["verify"]);
    if (!(await crypto.subtle.verify({ name: "Ed25519" }, key, b64.urlFrom(s), enc.encode(p)))) return false;
    const c = JSON.parse(dec.decode(b64.urlFrom(p)));
    return c.typ === "act" && c.jti === id && c.dev === device && c.exp > now ? c : false;
  } catch { return false; }
}

// Asks the license server for this device's seat. {activation, exp} or {error, ...}.
export async function requestActivation(url, token, device, move = false) {
  try {
    const r = await fetch(url.replace(/\/$/, "") + "/activate", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ license: String(token).trim(), device, kind: "browser", move }),
    });
    const j = await r.json().catch(() => ({}));
    return r.ok && j.activation ? j : { error: j.error || "offline", ...j };
  } catch { return { error: "offline" }; }
}

// ------------------------------------------------------------------ storage (IndexedDB)

function db() {
  return new Promise((resolve, reject) => {
    const r = indexedDB.open(DB_NAME, 1);
    r.onupgradeneeded = () => r.result.createObjectStore(STORE);
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}
async function kv(mode, fn) {
  const d = await db();
  return new Promise((resolve, reject) => {
    const tx = d.transaction(STORE, mode), st = tx.objectStore(STORE);
    const req = fn(st);
    tx.oncomplete = () => resolve(req && req.result);
    tx.onerror = () => reject(tx.error);
  });
}
const get = (k) => kv("readonly", (s) => s.get(k));
const put = (k, v) => kv("readwrite", (s) => s.put(v, k));
const del = (k) => kv("readwrite", (s) => s.delete(k));

// ------------------------------------------------------------------ workspace

let key = null, runs = [], license = null;
const listeners = [];
const emit = () => listeners.forEach((f) => f(state()));

// Playground mode (the PLAYGROUND switch in assets/i18n.js): every Pro feature is open, no key.
export const playground = () => !!(globalThis.SP && globalThis.SP.PLAYGROUND);

export function state() {
  return { unlocked: !!key, runs, license, pro: playground() || !!(license && license.ok), playground: playground() };
}
export function onChange(f) { listeners.push(f); }
export async function exists() { return !!(await get("meta")); }

export async function create(password) {
  if (!password || password.length < 8) throw new Error("short");
  const salt = crypto.getRandomValues(new Uint8Array(16));
  key = await deriveKey(password, salt);
  await put("meta", { v: 1, salt: b64.to(salt), iter: ITER, check: await seal(key, { ok: "sqlparity" }), created: Date.now() });
  runs = [];
  await save();
  await refreshLicense();
  emit();
}
export async function unlock(password) {
  const meta = await get("meta");
  if (!meta) throw new Error("none");
  const k = await deriveKey(password, b64.from(meta.salt), meta.iter);
  try { await open(k, meta.check); } catch { throw new Error("wrong"); }
  key = k;
  const box = await get("runs");
  runs = box ? await open(key, box) : [];
  await refreshLicense();
  emit();
}
export function lock() { key = null; runs = []; emit(); }
async function save() { if (key) await put("runs", await seal(key, runs)); }

export async function addRun(run) {
  if (!key || !(playground() || (license && license.ok))) return; // history is a Pro feature
  runs.unshift({ id: crypto.randomUUID(), ts: Date.now(), ...run });
  runs = runs.slice(0, MAX_RUNS);
  await save();
  emit();
}
export async function removeRun(id) { runs = runs.filter((r) => r.id !== id); await save(); emit(); }
export async function wipe() {
  key = null; runs = []; license = null;
  await del("meta"); await del("runs"); await del("license"); await del("activation");
  emit();
}

// Encrypted backup: the same sealed boxes, so it opens on another device with the same password.
export async function exportBackup() {
  return JSON.stringify({ app: "shiftproof", v: 1, meta: await get("meta"), runs: await get("runs"), license: await get("license") });
}
export async function importBackup(text, password) {
  const b = JSON.parse(text);
  if ((b.app !== "shiftproof" && b.app !== "sqlparity") || !b.meta) throw new Error("format");
  const k = await deriveKey(password, b64.from(b.meta.salt), b.meta.iter);
  try { await open(k, b.meta.check); } catch { throw new Error("wrong"); }
  await put("meta", b.meta);
  if (b.runs) await put("runs", b.runs);
  if (b.license) await put("license", b.license);
  await unlock(password);
}

// The license token is not secret from its owner, so it is stored as is: Pro works even while the
// workspace is locked, and without a workspace at all.
//
// With the license server on, Pro also needs this device's activation: a random device id made here
// (no fingerprint), sent with the key; the server answers with a signed activation for a few days,
// renewed on the way. A key shared with more people than its seats stops working for the extra ones.
let endpoint = ACTIVATE_URL;
export function _setEndpoint(u) { endpoint = u; } // tests

async function device() {
  let d = await get("device");
  if (!d) { d = b64.urlTo(crypto.getRandomValues(new Uint8Array(18))); await put("device", d); }
  return d;
}

// A subscription key comes back renewed from the license server: keep the new one.
async function adopt(a) {
  if (!a || !a.license) return null;
  const v = await verifyLicense(a.license);
  if (!v.ok) return null;
  await put("license", a.license);
  return v;
}

async function check(token, { move = false, wait = false } = {}) {
  let r = await verifyLicense(token);
  // an expired subscription key may still be paid: the server renews it while Stripe says so
  const renewable = !r.ok && r.reason === "expired" && r.claims && r.claims.sid && endpoint;
  if (!r.ok && !renewable) return r;
  if (!endpoint) return r;
  const id = await keyId(token, r.claims), dev = await device();
  if (renewable) {
    const a = await requestActivation(endpoint, token, dev, move);
    const v = await adopt(a);
    if (v && a.activation && (await verifyActivation(a.activation, id, dev))) {
      await put("activation", a.activation);
      return v;
    }
    return r;
  }
  const now = Date.now() / 1000;
  const held = await verifyActivation(await get("activation"), id, dev);
  if (held && !move) {
    if (held.exp - now < 2 * 86400) {
      const renew = refresh(token, dev, id); // renew in the background; offline keeps the one we hold
      if (wait) await renew;
    }
    return r;
  }
  const a = await requestActivation(endpoint, token, dev, move);
  if (a.activation && (await verifyActivation(a.activation, id, dev))) {
    await put("activation", a.activation);
    return (await adopt(a)) || r;
  }
  return { ok: false, reason: a.error === "expired" ? "expired" : a.error || "offline", claims: r.claims, info: a };
}
async function refresh(token, dev, id) {
  const a = await requestActivation(endpoint, token, dev);
  if (a.activation && (await verifyActivation(a.activation, id, dev))) { await put("activation", a.activation); await adopt(a); }
  else if (a.error && a.error !== "offline") { await del("activation"); await refreshLicense(); }
}

export async function setLicense(token, opts = {}) {
  const sig = await verifyLicense(token);
  if (sig.ok) await put("license", String(token).trim()); // kept even without a seat, to retry or move
  const r = sig.ok ? await check(token, opts) : sig;
  license = r.ok ? { ok: true, ...r.claims } : (sig.ok ? { ok: false, reason: r.reason, info: r.info, ...r.claims } : null);
  emit();
  return r;
}
export async function moveHere() {
  const t = await get("license");
  return t ? setLicense(t, { move: true }) : { ok: false, reason: "format" };
}
export async function clearLicense() {
  const t = await get("license");
  if (t && endpoint) {
    // frees this device's seat; best effort, the activation runs out anyway
    fetch(endpoint.replace(/\/$/, "") + "/release", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ license: t, device: await device() }) }).catch(() => {});
  }
  await del("license"); await del("activation"); license = null; emit();
}
export async function refreshLicense() {
  const t = await get("license");
  const r = t ? await check(t) : null;
  license = r && r.ok ? { ok: true, ...r.claims }
    : r && r.reason === "expired" ? { ok: false, expired: true, ...r.claims }
    : r && r.claims ? { ok: false, reason: r.reason, info: r.info, ...r.claims } : null;
  emit();
  return license;
}

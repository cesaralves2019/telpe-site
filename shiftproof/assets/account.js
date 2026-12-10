// Shiftproof workspace and license, entirely in the browser.
//
// There is no server and no account database. The "workspace" is a password that encrypts the
// run history on this device (PBKDF2 + AES-GCM, Web Crypto); nobody else, Telpe AI included, can
// read it. The license is a token signed with Telpe AI's private key and checked here with the
// public key below: paying unlocks Pro without any of the user's SQL leaving the browser.

// Public half of the license signing key (Ed25519, raw, base64). The private half never goes in
// this repository; it lives with whoever issues licenses (license/worker.js or license/issue.mjs).
export const LICENSE_PUBLIC_KEY = "L5orDFyg9eBvAdDODMknHzL3Hu7aB8CJJuZ6/d4NOtU=";
// Filled in when payments go live. Empty: the page shows the waitlist instead of a checkout.
export const CHECKOUT_URL = "";
export const CLAIM_URL = "";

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
    if (claims.v !== 1 || !claims.plan) return { ok: false, reason: "format" };
    if (claims.exp && claims.exp < now) return { ok: false, reason: "expired", claims };
    return { ok: true, claims };
  } catch (e) {
    // very old browsers have no Ed25519 in Web Crypto
    return { ok: false, reason: /Ed25519|Unrecognized|not supported/i.test(String(e)) ? "browser" : "format" };
  }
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

export function state() {
  return { unlocked: !!key, runs, license, pro: !!(license && license.ok) };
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
  if (!key || !(license && license.ok)) return; // history is a Pro feature
  runs.unshift({ id: crypto.randomUUID(), ts: Date.now(), ...run });
  runs = runs.slice(0, MAX_RUNS);
  await save();
  emit();
}
export async function removeRun(id) { runs = runs.filter((r) => r.id !== id); await save(); emit(); }
export async function wipe() {
  key = null; runs = []; license = null;
  await del("meta"); await del("runs"); await del("license");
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
export async function setLicense(token) {
  const r = await verifyLicense(token);
  if (r.ok) await put("license", String(token).trim());
  license = r.ok ? { ok: true, ...r.claims } : null;
  emit();
  return r;
}
export async function clearLicense() { await del("license"); license = null; emit(); }
export async function refreshLicense() {
  const t = await get("license");
  const r = t ? await verifyLicense(t) : null;
  license = r && r.ok ? { ok: true, ...r.claims } : (r && r.reason === "expired" ? { ok: false, expired: true, ...r.claims } : null);
  emit();
  return license;
}

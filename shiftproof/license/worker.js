// Shiftproof license server: a Cloudflare Worker (free plan is enough) with one KV namespace.
// It never sees SQL or data. It does two things:
//
//   /activate  a license key works on a limited number of devices (seats, 2 by default). The
//              device sends the key and a random device id made on that device; the Worker keeps
//              the list of device ids per key and answers with a short signed "activation" that the
//              browser or the CLI checks offline. Shared keys stop working on the third device.
//   /release   frees this device's seat (the device sends its own id).
//   /claim     turns a paid Stripe Checkout into a license key (when payments are switched on).
//              One-off payment (the migration pass): the key runs PASS_DAYS (90). Subscription: the
//              key runs to the end of the paid period and carries the subscription id; /activate
//              hands the device a fresh key while Stripe says the subscription is active.
//
// Bindings: KV namespace LICENSES. Secrets (wrangler secret put ...): LICENSE_PRIVATE_KEY (PKCS#8
// PEM, Ed25519, the pair of PUBLIC_KEY below), STRIPE_SECRET_KEY (only for /claim). Variables: ALLOWED_ORIGIN, SEATS, ACT_DAYS,
// LICENSE_DAYS, PASS_DAYS, GRACE_DAYS, MOVES (how many times a month a full key may move to a new device).
// Stored per key: the device ids, when each was first and last seen, and the moves. No IP, no name.

const enc = new TextEncoder(), dec = new TextDecoder();
const b64url = (u8) => btoa(String.fromCharCode(...new Uint8Array(u8))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const unb64url = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)), (c) => c.charCodeAt(0));
const DAY = 86400;

async function signingKey(pem) {
  const der = Uint8Array.from(atob(pem.replace(/-----[^-]+-----|\s/g, "")), (c) => c.charCodeAt(0));
  return crypto.subtle.importKey("pkcs8", der, { name: "Ed25519" }, false, ["sign"]);
}
// The public half is public (it is also in assets/account.js); LICENSE_PUBLIC_KEY overrides it in tests.
export const PUBLIC_KEY = "L5orDFyg9eBvAdDODMknHzL3Hu7aB8CJJuZ6/d4NOtU=";
async function publicKey(env) {
  const raw = Uint8Array.from(atob(env.LICENSE_PUBLIC_KEY || PUBLIC_KEY), (c) => c.charCodeAt(0));
  return crypto.subtle.importKey("raw", raw, { name: "Ed25519" }, false, ["verify"]);
}

export async function makeToken(pem, claims) {
  const payload = b64url(enc.encode(JSON.stringify({ v: 1, plan: "pro", ...claims })));
  const sig = await crypto.subtle.sign({ name: "Ed25519" }, await signingKey(pem), enc.encode(payload));
  return payload + "." + b64url(sig);
}

// The key's id: its jti when it has one; for keys issued before jti existed, a hash of the token.
export async function keyId(token, claims) {
  if (claims && typeof claims.jti === "string" && /^[\w-]{8,64}$/.test(claims.jti)) return claims.jti;
  const h = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(String(token).trim())));
  return "h" + [...h.slice(0, 12)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function readLicense(token, env, now) {
  const [p, s] = String(token || "").trim().split(".");
  if (!p || !s || p.length > 2000) return { error: "format" };
  let good = false;
  try { good = await crypto.subtle.verify({ name: "Ed25519" }, await publicKey(env), unb64url(s), enc.encode(p)); } catch { good = false; }
  if (!good) return { error: "signature" };
  let claims;
  try { claims = JSON.parse(dec.decode(unb64url(p))); } catch { return { error: "format" }; }
  if (claims.v !== 1 || !claims.plan || claims.typ) return { error: "format" };
  const id = await keyId(token, claims);
  if (claims.exp && claims.exp < now) return { error: "expired", claims, id };
  return { claims, id };
}

const json = (obj, status, cors) => new Response(JSON.stringify(obj), { status, headers: cors });

// The end of a subscription's paid period. Newer Stripe API versions keep it on the items.
const periodEnd = (sub) => (sub && (sub.current_period_end ||
  (sub.items && sub.items.data && sub.items.data[0] && sub.items.data[0].current_period_end))) || 0;

// A subscription key that runs out within a week (or already did) is renewed while Stripe says the
// subscription is paid. Stripe is asked at most every 12 hours per subscription.
async function renew(lic, env, now) {
  const c = lic.claims;
  if (!c.sid || !env.STRIPE_SECRET_KEY || (c.exp && c.exp - now > 7 * DAY)) return null;
  let s = JSON.parse((await env.LICENSES.get("sub:" + c.sid)) || "null");
  if (!s || now - s.at > 12 * 3600) {
    const r = await fetch(`https://api.stripe.com/v1/subscriptions/${encodeURIComponent(c.sid)}`, {
      headers: { Authorization: `Bearer ${env.STRIPE_SECRET_KEY}` },
    });
    if (!r.ok) return null;
    const sub = await r.json();
    s = { at: now, status: sub.status, end: periodEnd(sub) };
    await env.LICENSES.put("sub:" + c.sid, JSON.stringify(s));
  }
  if (!["active", "trialing"].includes(s.status) || !s.end) return null;
  const exp = s.end + Number(env.GRACE_DAYS || 3) * DAY;
  if (c.exp && exp <= c.exp) return null;
  const { v, plan, ...rest } = c;
  const license = await makeToken(env.LICENSE_PRIVATE_KEY, { ...rest, iat: now, exp });
  return { license, claims: { ...c, iat: now, exp } };
}

async function activate(body, env, cors, now) {
  const device = String(body.device || "");
  if (!/^[A-Za-z0-9_-]{16,64}$/.test(device)) return json({ error: "device" }, 400, cors);
  const lic = await readLicense(body.license, env, now);
  let renewed = null;
  if (!lic.error || lic.error === "expired") {
    renewed = lic.claims && lic.claims.sid ? await renew(lic, env, now) : null;
    if (renewed) { lic.claims = renewed.claims; delete lic.error; }
  }
  if (lic.error) return json({ error: lic.error }, lic.error === "expired" ? 403 : 400, cors);
  if (await env.LICENSES.get("revoked:" + lic.id)) return json({ error: "revoked" }, 403, cors);
  const seats = Math.max(1, Number(lic.claims.seats || env.SEATS || 2));
  const rec = JSON.parse((await env.LICENSES.get("act:" + lic.id)) || '{"devices":[],"moves":[]}');
  rec.moves = (rec.moves || []).filter((t) => t > now - 30 * DAY);
  const kind = body.kind === "cli" ? "cli" : "browser";
  let mine = rec.devices.find((d) => d.id === device), changed = false;
  if (!mine) {
    if (rec.devices.length >= seats) {
      const moves = Number(env.MOVES || 2);
      if (!body.move || rec.moves.length >= moves) {
        // the list says when each device was last seen, never which device it is
        return json({ error: "seats", seats, moves_left: Math.max(0, moves - rec.moves.length),
                      devices: rec.devices.map((d) => ({ kind: d.kind, last: d.last })) }, 409, cors);
      }
      rec.devices.sort((a, b) => a.last - b.last).shift(); // the device not seen for longest gives up its seat
      rec.moves.push(now);
    }
    mine = { id: device, kind, first: now, last: now };
    rec.devices.push(mine);
    changed = true;
  } else if (now - mine.last > DAY) {
    mine.last = now; // at most one write a day per device: the free plan allows 1,000 writes a day
    changed = true;
  }
  if (changed) await env.LICENSES.put("act:" + lic.id, JSON.stringify(rec));
  // Short-lived on purpose: a device that lost its seat stops being Pro within ACT_DAYS.
  let exp = now + Number(env.ACT_DAYS || 3) * DAY;
  if (lic.claims.exp) exp = Math.min(exp, lic.claims.exp);
  const activation = await makeToken(env.LICENSE_PRIVATE_KEY, { typ: "act", jti: lic.id, dev: device, iat: now, exp });
  const out = { activation, exp, seats, used: rec.devices.length };
  if (renewed) out.license = renewed.license; // the client keeps this one from now on
  return json(out, 200, cors);
}

async function release(body, env, cors, now) {
  const lic = await readLicense(body.license, env, now);
  if (lic.error && lic.error !== "expired") return json({ error: lic.error }, 400, cors);
  const id = lic.id || (await keyId(body.license, null));
  const rec = JSON.parse((await env.LICENSES.get("act:" + id)) || '{"devices":[],"moves":[]}');
  const before = rec.devices.length;
  rec.devices = rec.devices.filter((d) => d.id !== String(body.device || ""));
  if (rec.devices.length !== before) await env.LICENSES.put("act:" + id, JSON.stringify(rec));
  return json({ released: before - rec.devices.length }, 200, cors);
}

async function claim(url, env, cors) {
  const id = url.searchParams.get("session_id") || "";
  if (!/^cs_(test|live)_[A-Za-z0-9]+$/.test(id)) return json({ error: "bad session" }, 400, cors);
  const r = await fetch(`https://api.stripe.com/v1/checkout/sessions/${id}?expand[]=subscription`, {
    headers: { Authorization: `Bearer ${env.STRIPE_SECRET_KEY}` },
  });
  if (!r.ok) return json({ error: "unknown session" }, 404, cors);
  const s = await r.json();
  if (s.payment_status !== "paid" && s.status !== "complete") return json({ error: "not paid" }, 402, cors);
  const now = Math.floor(Date.now() / 1000);
  const sub = s.subscription;
  const subscription = s.mode === "subscription";
  // Subscription: to the end of the paid period (renewed by /activate). One-off: the migration pass.
  const exp = subscription
    ? Math.max(periodEnd(sub), now + Number(env.LICENSE_DAYS || 35) * DAY) + Number(env.GRACE_DAYS || 3) * DAY
    : now + Number(env.PASS_DAYS || 90) * DAY;
  // sub is the Stripe customer id: enough to find the payment, nothing about the person.
  // jti is the checkout session, so claiming the same checkout twice gives the same seats.
  const claims = { sub: s.customer || s.id, jti: id.slice(-40), iat: now, exp };
  const sid = sub && (typeof sub === "string" ? sub : sub.id);
  if (subscription && sid) claims.sid = sid;
  const token = await makeToken(env.LICENSE_PRIVATE_KEY, claims);
  return json({ license: token, exp }, 200, cors);
}

export default {
  async fetch(request, env) {
    const cors = { "Access-Control-Allow-Origin": env.ALLOWED_ORIGIN || "https://telpe.ai", "Content-Type": "application/json",
                   "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Access-Control-Allow-Headers": "Content-Type", "Cache-Control": "no-store" };
    const url = new URL(request.url);
    if (request.method === "OPTIONS") return new Response(null, { headers: cors });
    const now = Math.floor(Date.now() / 1000);
    try {
      if (url.pathname === "/claim") return await claim(url, env, cors);
      if (request.method === "POST" && (url.pathname === "/activate" || url.pathname === "/release")) {
        const text = await request.text();
        if (text.length > 4000) return json({ error: "format" }, 413, cors);
        let body;
        try { body = JSON.parse(text); } catch { return json({ error: "format" }, 400, cors); }
        return url.pathname === "/activate" ? await activate(body, env, cors, now) : await release(body, env, cors, now);
      }
      if (url.pathname === "/") return json({ service: "shiftproof-license", ok: true }, 200, cors);
      return json({ error: "not found" }, 404, cors);
    } catch (e) {
      return json({ error: "server" }, 500, cors);
    }
  },
};

// Shiftproof license issuer: a Cloudflare Worker (free plan is enough) that turns a paid Stripe
// Checkout into a signed license token. It never sees SQL; it only asks Stripe whether a checkout
// session was paid. Not deployed yet: see README.md in this folder.
//
// Secrets (wrangler secret put ...): STRIPE_SECRET_KEY, LICENSE_PRIVATE_KEY (PKCS#8 PEM, Ed25519).
// Variables: ALLOWED_ORIGIN = https://telpe.ai, LICENSE_DAYS = 35 (subscriptions; one-time = lifetime).

const b64url = (u8) => btoa(String.fromCharCode(...new Uint8Array(u8))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

async function signingKey(pem) {
  const der = Uint8Array.from(atob(pem.replace(/-----[^-]+-----|\s/g, "")), (c) => c.charCodeAt(0));
  return crypto.subtle.importKey("pkcs8", der, { name: "Ed25519" }, false, ["sign"]);
}

export async function makeToken(pem, claims) {
  const payload = b64url(new TextEncoder().encode(JSON.stringify({ v: 1, plan: "pro", ...claims })));
  const sig = await crypto.subtle.sign({ name: "Ed25519" }, await signingKey(pem), new TextEncoder().encode(payload));
  return payload + "." + b64url(sig);
}

export default {
  async fetch(request, env) {
    const cors = { "Access-Control-Allow-Origin": env.ALLOWED_ORIGIN || "https://telpe.ai", "Content-Type": "application/json" };
    const url = new URL(request.url);
    if (request.method === "OPTIONS") return new Response(null, { headers: cors });
    if (url.pathname !== "/claim") return new Response('{"error":"not found"}', { status: 404, headers: cors });
    const id = url.searchParams.get("session_id") || "";
    if (!/^cs_(test|live)_[A-Za-z0-9]+$/.test(id)) return new Response('{"error":"bad session"}', { status: 400, headers: cors });
    const r = await fetch(`https://api.stripe.com/v1/checkout/sessions/${id}?expand[]=subscription`, {
      headers: { Authorization: `Bearer ${env.STRIPE_SECRET_KEY}` },
    });
    if (!r.ok) return new Response('{"error":"unknown session"}', { status: 404, headers: cors });
    const s = await r.json();
    if (s.payment_status !== "paid" && s.status !== "complete") return new Response('{"error":"not paid"}', { status: 402, headers: cors });
    const now = Math.floor(Date.now() / 1000);
    const sub = s.subscription;
    const exp = s.mode === "subscription"
      ? Math.max((sub && sub.current_period_end) || 0, now + Number(env.LICENSE_DAYS || 35) * 86400)
      : 0;
    // sub is the Stripe customer id: enough to find the payment, nothing about the person.
    const token = await makeToken(env.LICENSE_PRIVATE_KEY, { sub: s.customer || s.id, iat: now, exp });
    return new Response(JSON.stringify({ license: token, exp }), { headers: cors });
  },
};

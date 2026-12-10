# Shiftproof licenses

No server keeps user data. Pro is a signed token checked in the browser (`assets/account.js`).

- `issue.mjs`: make the key pair once, issue tokens by hand (`node issue.mjs issue key.pem --lifetime`).
- `worker.js`: a Cloudflare Worker that issues a token after a paid Stripe Checkout.

## Switching payments on (later)

1. Stripe: create the product and a Payment Link. Set its success URL to
   `https://telpe.ai/shiftproof/thanks.html?session_id={CHECKOUT_SESSION_ID}`.
2. Cloudflare (free plan): `npx wrangler deploy license/worker.js --name shiftproof-license`, then
   `wrangler secret put STRIPE_SECRET_KEY` and `wrangler secret put LICENSE_PRIVATE_KEY` (the PEM file).
3. In `assets/account.js` set `CHECKOUT_URL` to the Payment Link and `CLAIM_URL` to
   `https://shiftproof-license.<account>.workers.dev/claim`.

Never commit the private key: the whole repository is public and served on telpe.ai.

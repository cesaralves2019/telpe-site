# Shiftproof licenses

No server keeps user data. Pro is a signed token checked in the browser (`assets/account.js`).

- `issue.mjs`: make the key pair once, issue tokens by hand (`node issue.mjs issue key.pem --lifetime`).
- `worker.js`: a Cloudflare Worker (free plan, one KV namespace). `/activate` gives each key a
  limited number of devices (2 by default, `--seats N` when issuing); the browser and the CLI hold a
  signed activation for 3 days and renew it on the way. A full key can move to a new device twice a
  month (the device not seen for longest loses Pro). `/claim` issues a token after a paid Stripe Checkout.

## Switching the license server on

Add three repository secrets: `CLOUDFLARE_API_TOKEN` (permissions "Workers Scripts: Edit" and
"Workers KV Storage: Edit"), `CLOUDFLARE_ACCOUNT_ID`, `LICENSE_PRIVATE_KEY` (the PEM file). Then run
the workflow "Shiftproof license server" (Actions tab). It deploys the Worker, checks it answers,
and sets `ACTIVATE_URL` in `assets/account.js` and `engine/license.py`. Until then keys are checked
offline only and can be reused.

Cancel a key: `npx wrangler kv key put --binding LICENSES "revoked:<jti>" 1` (the jti is inside the
key's payload). Free a key's seats: `npx wrangler kv key delete --binding LICENSES "act:<jti>"`.

## Switching payments on

1. Stripe: one Payment Link per product: the migration pass (one-time payment), Pro monthly and
   Pro yearly (subscriptions). Success URL for each:
   `https://telpe.ai/shiftproof/thanks.html?session_id={CHECKOUT_SESSION_ID}`.
2. Cloudflare: the license server above, plus `wrangler secret put STRIPE_SECRET_KEY`. A restricted
   key is enough: read access to Checkout Sessions and Subscriptions.
3. In `assets/account.js` fill `CHECKOUT` with the three Payment Links (`pass`, `pro_month`,
   `pro_year`) and set `CLAIM_URL` to `https://shiftproof-license.<account>.workers.dev/claim`. The
   pricing buttons then go to checkout and the "launching soon" badges disappear.

What the buyer gets:
- One-time payment: a key for `PASS_DAYS` (90 by default). No lifetime keys come out of Stripe.
- Subscription: a key to the end of the paid period plus `GRACE_DAYS` (3), carrying the subscription
  id. When it is a week from running out (or already ran out), `/activate` asks Stripe (at most every
  12 hours per subscription) and, while the subscription is active, answers with a renewed key that
  the browser and the CLI keep. Cancelled or unpaid: no renewal, Pro ends with the period.

Never commit the private key: the whole repository is public and served on telpe.ai.

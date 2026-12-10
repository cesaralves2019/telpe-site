// Shiftproof licenses from the command line (Node 20+, no dependencies).
//
//   node issue.mjs keygen <private-key-file>      new key pair; prints the public key for assets/account.js
//   node issue.mjs issue <private-key-file> [--days 35 | --lifetime] [--sub ref] [--seats 2]
//                                                  prints a license token to give the customer
//                                                  (works on --seats devices once the license server is on)
//   node issue.mjs verify <public-key-base64> <token>
//
// The private key file must never be committed: the whole repository is public.
import { generateKeyPairSync, createPrivateKey, createPublicKey, sign, verify, randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";

const b64url = (b) => Buffer.from(b).toString("base64url");

export function rawPublicKey(publicKey) {
  return publicKey.export({ format: "der", type: "spki" }).subarray(-32).toString("base64");
}

// jti is the key's own id: the license server counts devices per jti. seats = devices allowed.
export function issue(privatePem, { days = 35, lifetime = false, sub = randomUUID(), plan = "pro", seats = 0, now = Date.now() } = {}) {
  const iat = Math.floor(now / 1000);
  const claims = { v: 1, plan, sub, jti: randomUUID().replace(/-/g, ""), iat, exp: lifetime ? 0 : iat + days * 86400 };
  if (seats) claims.seats = seats;
  const payload = b64url(JSON.stringify(claims));
  const sig = sign(null, Buffer.from(payload), createPrivateKey(privatePem));
  return payload + "." + b64url(sig);
}

export function check(publicB64, token) {
  const [p, s] = token.split(".");
  const der = Buffer.concat([Buffer.from("302a300506032b6570032100", "hex"), Buffer.from(publicB64, "base64")]);
  const key = createPublicKey({ key: der, format: "der", type: "spki" });
  return verify(null, Buffer.from(p), key, Buffer.from(s, "base64url")) ? JSON.parse(Buffer.from(p, "base64url")) : null;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const [cmd, a, b, ...rest] = process.argv.slice(2);
  if (cmd === "keygen" && a) {
    const { publicKey, privateKey } = generateKeyPairSync("ed25519");
    writeFileSync(a, privateKey.export({ format: "pem", type: "pkcs8" }), { mode: 0o600 });
    console.log("private key written to", a, "(keep it out of git)");
    console.log("public key:", rawPublicKey(publicKey));
  } else if (cmd === "issue" && a) {
    const args = [b, ...rest].filter(Boolean);
    const opt = (n) => { const i = args.indexOf(n); return i >= 0 ? args[i + 1] : undefined; };
    console.log(issue(readFileSync(a, "utf8"), { days: Number(opt("--days") || 35), lifetime: args.includes("--lifetime"), sub: opt("--sub"), seats: Number(opt("--seats") || 0) }));
  } else if (cmd === "verify" && a && b) {
    console.log(check(a, b) || "INVALID");
  } else {
    console.log("usage: node issue.mjs keygen <file> | issue <file> [--days N | --lifetime] [--sub ref] [--seats N] | verify <pubkey> <token>");
    process.exit(2);
  }
}

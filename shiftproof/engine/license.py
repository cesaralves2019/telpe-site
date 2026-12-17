"""Shiftproof Pro license check for the command line, offline and with no dependency.

The same token the browser takes ("<payload>.<signature>", base64url, Ed25519) is read from
--license or the SHIFTPROOF_LICENSE environment variable. The signature is checked against the
public key below (the same one in assets/account.js).

When the license server is on (ACTIVATE_URL set), the key also needs a seat for this machine: the
key and a random machine id (in CI, a hash of the repository name) go to the server once every few
days, and the signed answer is kept in ~/.shiftproof. No SQL, data or file name is ever sent.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time

PUBLIC_KEY = "L5orDFyg9eBvAdDODMknHzL3Hu7aB8CJJuZ6/d4NOtU="
# Set by .github/workflows/shiftproof-license.yml when the license server is deployed.
ACTIVATE_URL = ""
# Playground mode, the same switch as PLAYGROUND in assets/i18n.js: with no key, every Pro feature
# is open. SHIFTPROOF_PLAYGROUND=0 turns it off (the tests do, to keep checking the paid limits).
PLAYGROUND = True

# ---------------------------------------------------------------- Ed25519 verification (RFC 8032, section 5.1.7)
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    A = (y1 - x1) * (y2 - x2) % _P
    B = (y1 + x1) * (y2 + x2) % _P
    C = 2 * t1 * t2 * _D % _P
    Dd = 2 * z1 * z2 % _P
    E, F, G, H = B - A, Dd - C, Dd + C, B + A
    return (E * F % _P, G * H % _P, F * G % _P, E * H % _P)


def _mul(s, pt):
    q = (0, 1, 1, 0)
    while s:
        if s & 1:
            q = _add(q, pt)
        pt = _add(pt, pt)
        s >>= 1
    return q


def _eq(a, b):
    x1, y1, z1, _ = a
    x2, y2, z2, _ = b
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _x(y, sign):
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _I % _P
    if (x * x - x2) % _P:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _point(b):
    y = int.from_bytes(b, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _x(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


_G = _point((4 * pow(5, _P - 2, _P) % _P).to_bytes(32, "little"))


def ed25519_verify(public, msg, sig):
    if len(public) != 32 or len(sig) != 64:
        return False
    A, R = _point(public), _point(sig[:32])
    s = int.from_bytes(sig[32:], "little")
    if A is None or R is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + public + msg).digest(), "little") % _L
    return _eq(_mul(s, _G), _add(R, _mul(h, A)))


# ---------------------------------------------------------------- the token

def _unb64url(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def check(token, public_b64=None, now=None):
    """{ok, reason, claims}: the same answers as verifyLicense in assets/account.js."""
    try:
        p, s = str(token or "").strip().split(".")
        if not ed25519_verify(base64.b64decode(public_b64 or PUBLIC_KEY), p.encode(), _unb64url(s)):
            return {"ok": False, "reason": "signature"}
        claims = json.loads(_unb64url(p))
        if claims.get("v") != 1 or not claims.get("plan") or claims.get("typ"):
            return {"ok": False, "reason": "format"}
        if claims.get("exp") and claims["exp"] < (now if now is not None else time.time()):
            return {"ok": False, "reason": "expired", "claims": claims}
        return {"ok": True, "claims": claims}
    except Exception:
        return {"ok": False, "reason": "format"}


WHY = {
    "none": "no key found", "format": "this is not a Shiftproof key", "signature": "this key was not issued by Telpe AI",
    "expired": "the key has expired", "seats": "the key is already in use on all the machines it allows",
    "revoked": "the key was cancelled", "offline": "the license server could not be reached",
    "server": "the license server had a problem", "device": "the machine id was refused",
}


def why(r):
    return WHY.get(r.get("reason"), str(r.get("reason")))


def key_id(token, claims):
    """The key's id as the license server counts it (same rule as keyId in assets/account.js)."""
    j = (claims or {}).get("jti")
    if isinstance(j, str) and 8 <= len(j) <= 64 and all(ch.isalnum() or ch in "_-" for ch in j):
        return j
    return "h" + hashlib.sha256(str(token).strip().encode()).digest()[:12].hex()


def check_activation(act, kid, device, now=None):
    try:
        p, s = str(act or "").split(".")
        if not ed25519_verify(base64.b64decode(PUBLIC_KEY), p.encode(), _unb64url(s)):
            return None
        c = json.loads(_unb64url(p))
        ok = c.get("typ") == "act" and c.get("jti") == kid and c.get("dev") == device and c.get("exp", 0) > (now or time.time())
        return c if ok else None
    except Exception:
        return None


def _home():
    d = os.environ.get("SHIFTPROOF_HOME") or os.path.join(os.path.expanduser("~"), ".shiftproof")
    os.makedirs(d, exist_ok=True)
    return d


def device_id():
    if os.environ.get("SHIFTPROOF_DEVICE"):
        return os.environ["SHIFTPROOF_DEVICE"]
    if os.environ.get("GITHUB_REPOSITORY"):  # CI runners are new every time: the repository is the "machine"
        return "gh" + hashlib.sha256(("github:" + os.environ["GITHUB_REPOSITORY"]).encode()).hexdigest()[:30]
    f = os.path.join(_home(), "device")
    try:
        with open(f) as fh:
            d = fh.read().strip()
        if d:
            return d
    except OSError:
        pass
    d = base64.urlsafe_b64encode(os.urandom(18)).decode().rstrip("=")
    with open(f, "w") as fh:
        fh.write(d)
    return d


def activate(token, kid, device, url):
    import urllib.request
    body = json.dumps({"license": str(token).strip(), "device": device, "kind": "cli"}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/activate", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"error": "server"}
    except Exception:
        return {"error": "offline"}


def seat(token, claims, url=None, now=None):
    """{ok, reason}: this machine's seat for the key, from the cache or from the license server."""
    url = url if url is not None else (os.environ.get("SHIFTPROOF_ACTIVATE_URL") or ACTIVATE_URL)
    if not url:
        return {"ok": True}
    kid, dev = key_id(token, claims), device_id()
    cache = os.path.join(_home(), "activation-" + kid + ".json")
    held = None
    try:
        with open(cache) as fh:
            held = check_activation(json.load(fh).get("activation"), kid, dev, now)
    except (OSError, ValueError):
        pass
    if held and held["exp"] - (now or time.time()) > 2 * 86400:
        return {"ok": True}
    a = activate(token, kid, dev, url)
    if a.get("activation") and check_activation(a["activation"], kid, dev, now):
        with open(cache, "w") as fh:
            json.dump({"activation": a["activation"]}, fh)
        # a subscription key comes back renewed while it is paid: keep it for the next runs
        if a.get("license") and check(a["license"], now=now)["ok"]:
            with open(os.path.join(_home(), "license-" + kid + ".txt"), "w") as fh:
                fh.write(a["license"])
            return {"ok": True, "license": a["license"]}
        return {"ok": True}
    if held and a.get("error") == "offline":
        return {"ok": True}  # the one we hold is still good for a while
    return {"ok": False, "reason": a.get("error") or "offline", "info": a}


def current(token=None):
    """The license from --license, then SHIFTPROOF_LICENSE, with this machine's seat."""
    t = token or os.environ.get("SHIFTPROOF_LICENSE", "")
    if not t and PLAYGROUND and os.environ.get("SHIFTPROOF_PLAYGROUND", "1") != "0":
        return {"ok": True, "claims": {"v": 1, "plan": "playground", "sub": "playground", "iat": 0, "exp": 0}}
    if not t:
        return {"ok": False, "reason": "none"}
    r = check(t)
    claims = r.get("claims") or {}
    if claims:
        # a renewed copy of this subscription key, kept by an earlier run, wins when it runs longer
        try:
            with open(os.path.join(_home(), "license-" + key_id(t, claims) + ".txt")) as fh:
                kept = fh.read().strip()
            k = check(kept)
            if k["ok"] and k["claims"].get("jti") == claims.get("jti") and k["claims"].get("exp", 0) > claims.get("exp", 0):
                t, r = kept, k
        except OSError:
            pass
    url = os.environ.get("SHIFTPROOF_ACTIVATE_URL") or ACTIVATE_URL
    renewable = not r["ok"] and r.get("reason") == "expired" and claims.get("sid") and url
    if not r["ok"] and not renewable:
        return r
    s = seat(t, r["claims"])
    if s.get("license"):
        r = check(s["license"])
    return r if s["ok"] and r["ok"] else {"ok": False, "reason": s.get("reason") or r.get("reason"), "claims": r.get("claims"), "info": s.get("info")}

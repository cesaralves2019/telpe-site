"""Shiftproof Pro license check for the command line, offline and with no dependency.

The same token the browser takes ("<payload>.<signature>", base64url, Ed25519) is read from
--license or the SHIFTPROOF_LICENSE environment variable. The signature is checked against the
public key below (the same one in assets/account.js). Nothing is sent anywhere.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time

PUBLIC_KEY = "L5orDFyg9eBvAdDODMknHzL3Hu7aB8CJJuZ6/d4NOtU="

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
        if claims.get("v") != 1 or not claims.get("plan"):
            return {"ok": False, "reason": "format"}
        if claims.get("exp") and claims["exp"] < (now if now is not None else time.time()):
            return {"ok": False, "reason": "expired", "claims": claims}
        return {"ok": True, "claims": claims}
    except Exception:
        return {"ok": False, "reason": "format"}


def current(token=None):
    """The license from --license, then SHIFTPROOF_LICENSE."""
    t = token or os.environ.get("SHIFTPROOF_LICENSE", "")
    return check(t) if t else {"ok": False, "reason": "none"}

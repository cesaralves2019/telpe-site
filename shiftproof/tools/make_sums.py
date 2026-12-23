"""engine/SHA256SUMS: the checksums of the files the docs download with curl. Run it after changing any of them.
    python shiftproof/tools/make_sums.py
"""
import hashlib
import os
import re

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
names = [n + ".py" for n in re.search(r"engine/\{([\w,]+)\}\.py", readme)[1].split(",")] + ["functions.json"]
with open(os.path.join(ROOT, "engine", "SHA256SUMS"), "w", encoding="utf-8") as out:
    for n in sorted(names):
        out.write(hashlib.sha256(open(os.path.join(ROOT, "engine", n), "rb").read()).hexdigest() + "  " + n + "\n")

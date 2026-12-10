"""Shiftproof Pro in a pull request: convert the changed SQL, optionally verify it on both databases, and
keep one comment on the pull request up to date. Runs inside the action; talks only to the GitHub API
(and to the databases the user configured)."""
import fnmatch
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import cli  # noqa: E402
from prcomment import MARK  # noqa: E402

SQLISH = (".sql", ".py", ".bteq", ".btq", ".ddl", ".prc", ".pks", ".pkb", ".cbl", ".cob", ".cpy", ".pco", ".sqb", ".hql")


def api(method, path, body=None):
    url = os.environ.get("GITHUB_API_URL", "https://api.github.com") + path
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None, headers={
        "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"], "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json", "User-Agent": "shiftproof-action"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or "null")


def wanted(path, patterns):
    for p in patterns:
        p = p.rstrip("/")
        if path == p or path.startswith(p + "/") or fnmatch.fnmatch(path, p):
            return True
    return False


def main():
    event = json.load(open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8"))
    pr = (event.get("pull_request") or {}).get("number")
    if not pr:
        print("shiftproof: not a pull request, no comment")
        return 0
    repo = os.environ["GITHUB_REPOSITORY"]
    patterns = os.environ.get("SP_PATHS", "").split()
    changed, page = [], 1
    while True:
        batch = api("GET", f"/repos/{repo}/pulls/{pr}/files?per_page=100&page={page}")
        changed += [f["filename"] for f in batch if f.get("status") != "removed"]
        if len(batch) < 100:
            break
        page += 1
    files = [f for f in changed if f.lower().endswith(SQLISH) and wanted(f, patterns) and os.path.isfile(f)]
    if not files:
        print("shiftproof: no SQL changed in this pull request")
        return 0
    base = ["--from", os.environ["SP_FROM"], "--to", os.environ["SP_TO"], "--lang", os.environ.get("SP_LANG", "en")]
    baseline = os.environ.get("SP_BASELINE") or "shiftproof_verified.json"
    code = 0
    extra = []
    if os.environ.get("SP_SOURCE_URL") and os.environ.get("SP_TARGET_URL"):
        out = os.path.join(os.environ.get("RUNNER_TEMP", "."), "shiftproof_verify.json")
        # the updated list is written next to the old one, for the team to commit when they are happy
        code = cli.main(["verify", *files, *base, "--source-url", os.environ["SP_SOURCE_URL"],
                         "--target-url", os.environ["SP_TARGET_URL"], "--json", out, "--baseline", baseline])
        extra = ["--verify-json", out]
    md = os.path.join(os.environ.get("RUNNER_TEMP", "."), "shiftproof_comment.md")
    cli.main(["pr", *files, *base, "--baseline", baseline, "--out", md, *extra])
    body = open(md, encoding="utf-8").read()
    mine, page = None, 1
    while mine is None:
        batch = api("GET", f"/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}")
        mine = next((c for c in batch if MARK in (c.get("body") or "")), None)
        if len(batch) < 100:
            break
        page += 1
    if mine:
        api("PATCH", f"/repos/{repo}/issues/comments/{mine['id']}", {"body": body})
        print(f"shiftproof: comment updated on #{pr}")
    else:
        api("POST", f"/repos/{repo}/issues/{pr}/comments", {"body": body})
        print(f"shiftproof: comment posted on #{pr}")
    return 1 if code == 1 else 0


if __name__ == "__main__":
    sys.exit(main())

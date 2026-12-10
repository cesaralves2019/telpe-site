"""Pull request comments (Pro): what changed, what to look at, what is already proven; one comment kept up to date."""
import json
import os
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import cli  # noqa: E402
import prcomment as P  # noqa: E402
import shiftproof as S  # noqa: E402
import verify as V  # noqa: E402
from test_verify import _keys, db  # noqa: E402

A = "CREATE VIEW daily AS SELECT customer_id, SUM(amount) / COUNT(*) AS avg_amt FROM orders GROUP BY customer_id"
B = "CREATE VIEW names AS SELECT customer_id, UPPER(name) AS nm FROM customers"


def conv(sql):
    return json.loads(S.convert(sql, json.dumps({"source": "postgres", "target": "sqlite"})))


def test_free_gets_the_pro_note_only():
    md = P.comment(conv(A), pro=False)
    assert md.startswith(P.MARK) and "Pro" in md and "| `daily`" not in md


def test_verified_changed_and_new_objects_are_told_apart():
    r = conv(A + ";\n" + B)
    base = {"objects": {"daily": {"verified_at": "2026-12-01T10:00:00+00:00", "sql": V.sql_hash(r["items"][0]["source"])},
                        "names": {"verified_at": "2026-12-02T10:00:00+00:00", "sql": "0000"},
                        "other": {"verified_at": "2026-12-03T10:00:00+00:00"}}}
    md = P.comment(r, base, files=["a.sql"])
    assert "| `daily` | ✅ converts as is | ✅ verified 2026-12-01 |" in md
    assert "| `names` |" in md and "changed since it was verified on 2026-12-02" in md
    assert "3 object(s) verified" in md
    md = P.comment(conv("CREATE VIEW fresh AS SELECT 1 AS x"), base, lang="pt")
    assert "ainda não conferido" in md and "converte como está" in md


def test_a_run_in_this_pull_request_wins():
    r = conv(A)
    md = P.comment(r, {"objects": {}}, [{"name": "daily", "status": "mismatched"}])
    assert "❌ DIFFERENT in this run" in md and "cli.py verify" not in md


def test_sql_hash_ignores_layout_and_comments():
    assert V.sql_hash("SELECT a\n  FROM t; -- x") == V.sql_hash("select a from t")
    assert V.sql_hash("select a from t") != V.sql_hash("select b from t")


class GitHub(BaseHTTPRequestHandler):
    comments, calls = [], []

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        GitHub.calls.append(("GET", self.path))
        if "/pulls/7/files" in self.path:
            return self._send([{"filename": "views/a.sql", "status": "modified"}, {"filename": "README.md", "status": "modified"},
                               {"filename": "views/old.sql", "status": "removed"}] if "page=1" in self.path else [])
        return self._send(GitHub.comments)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        GitHub.calls.append(("POST", self.path))
        GitHub.comments.append({"id": 99, "body": body["body"]})
        self._send({"id": 99}, 201)

    def do_PATCH(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        GitHub.calls.append(("PATCH", self.path))
        GitHub.comments[0]["body"] = body["body"]
        self._send({"id": 99})


def test_the_action_posts_once_then_updates(tmp_path, monkeypatch):
    import license as L
    pub, tok = _keys(tmp_path)
    monkeypatch.setattr(L, "PUBLIC_KEY", pub)
    sys.path.insert(0, os.path.join(HERE, "..", "action"))
    import comment as action
    srv = ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        (tmp_path / "views").mkdir()
        (tmp_path / "views" / "a.sql").write_text(A)
        db(tmp_path / "src.db")
        db(tmp_path / "dst.db")
        (tmp_path / "event.json").write_text(json.dumps({"pull_request": {"number": 7}}))
        env = dict(GITHUB_TOKEN="t", GITHUB_REPOSITORY="acme/repo", GITHUB_EVENT_PATH=str(tmp_path / "event.json"),
                   GITHUB_API_URL=f"http://127.0.0.1:{srv.server_port}", RUNNER_TEMP=str(tmp_path), SHIFTPROOF_LICENSE=tok,
                   SP_FROM="postgres", SP_TO="sqlite", SP_PATHS="views/", SP_LANG="en",
                   SP_SOURCE_URL=f"sqlite:///{tmp_path / 'src.db'}", SP_TARGET_URL=f"sqlite:///{tmp_path / 'dst.db'}")
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.chdir(tmp_path)
        assert action.main() == 0
        assert [c[0] for c in GitHub.calls if c[0] != "GET"] == ["POST"]
        body = GitHub.comments[0]["body"]
        assert body.startswith(P.MARK) and "| `daily` |" in body and "✅ matched in this run" in body
        assert json.loads((tmp_path / "shiftproof_verified.json").read_text())["objects"]["daily"]["sql"]
        assert action.main() == 0 and [c[0] for c in GitHub.calls if c[0] != "GET"] == ["POST", "PATCH"]
        assert len(GitHub.comments) == 1
    finally:
        srv.shutdown()

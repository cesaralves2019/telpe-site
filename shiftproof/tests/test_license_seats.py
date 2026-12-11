"""The CLI against the real license Worker code (run by Node on a local port, with a test key pair)."""
import json
import os
import shutil
import socket
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "engine"))
import license as LIC  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


def _node(*args, cwd=None):
    return subprocess.run(["node", *args], capture_output=True, text=True, cwd=cwd, check=True).stdout


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("lic")
    pem = tmp / "k.pem"
    out = _node(os.path.join(HERE, "..", "license", "issue.mjs"), "keygen", str(pem))
    pub = out.strip().split("public key:")[1].strip()
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    p = subprocess.Popen(["node", os.path.join(HERE, "js", "license-server.mjs"), str(port), str(pem), pub, "SEATS=1", "MOVES=0"],
                         stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready"
    yield {"url": f"http://127.0.0.1:{port}", "pem": str(pem), "pub": pub}
    p.terminate()


def key(server, *extra):
    return _node(os.path.join(HERE, "..", "license", "issue.mjs"), "issue", server["pem"], "--days", "30", *extra).strip()


@pytest.fixture
def machine(tmp_path, monkeypatch, server):
    monkeypatch.setattr(LIC, "PUBLIC_KEY", server["pub"])
    monkeypatch.setenv("SHIFTPROOF_ACTIVATE_URL", server["url"])
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("SHIFTPROOF_DEVICE", raising=False)

    def at(name):
        monkeypatch.setenv("SHIFTPROOF_HOME", str(tmp_path / name))
    at("a")
    return at


def test_one_seat_one_machine(server, machine):
    k = key(server)
    assert LIC.current(k)["ok"]
    assert LIC.current(k)["ok"], "the same machine again"
    machine("b")
    r = LIC.current(k)
    assert not r["ok"] and r["reason"] == "seats"
    assert "in use" in LIC.why(r)


def test_activation_is_cached(server, machine, monkeypatch):
    k = key(server)
    assert LIC.current(k)["ok"]
    monkeypatch.setenv("SHIFTPROOF_ACTIVATE_URL", "http://127.0.0.1:9")  # nothing listens there
    assert LIC.current(k)["ok"], "works offline with the activation it holds"
    machine("c")
    assert LIC.current(k)["reason"] == "offline"


def test_ci_counts_the_repository(server, machine, monkeypatch):
    k = key(server)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/warehouse")
    assert LIC.current(k)["ok"]
    machine("runner2")  # a new runner, same repository
    assert LIC.current(k)["ok"]
    monkeypatch.setenv("GITHUB_REPOSITORY", "someone/else")
    assert LIC.current(k)["reason"] == "seats"


def test_no_server_means_offline_check_only(server, machine, monkeypatch):
    monkeypatch.delenv("SHIFTPROOF_ACTIVATE_URL")
    monkeypatch.setattr(LIC, "ACTIVATE_URL", "")
    assert LIC.current(key(server))["ok"]


def test_cli_copy_refuses_a_key_without_seat(server, machine, tmp_path):
    import cli
    k = key(server)
    assert LIC.current(k)["ok"]
    machine("d")
    rc = cli.main(["copy", "--from", "sqlite", "--to", "duckdb", "--tables", "t", "--license", k, "--kit", str(tmp_path / "kit")])
    assert rc == 2


def _token(server, claims):
    js = ("import { makeToken } from '" + os.path.join(HERE, "..", "license", "worker.js") + "';"
          "import { readFileSync } from 'node:fs';"
          "console.log(await makeToken(readFileSync(process.argv[1], 'utf8'), JSON.parse(process.argv[2])));")
    return _node("--input-type=module", "-e", js, server["pem"], json.dumps(claims)).strip()


def test_renewed_subscription_key_is_kept_and_used(server, machine, monkeypatch):
    import time
    now = int(time.time())
    old = _token(server, {"sub": "cus_1", "sid": "sub_1", "jti": "renewtest01", "iat": now - 40 * 86400, "exp": now - 60})
    new = _token(server, {"sub": "cus_1", "sid": "sub_1", "jti": "renewtest01", "iat": now, "exp": now + 30 * 86400})
    real = LIC.activate

    def fake(token, kid, device, url):
        a = real(new, kid, device, url)  # the real server gives the seat; it answers with the renewed key
        return dict(a, license=new)
    monkeypatch.setattr(LIC, "activate", fake)
    r = LIC.current(old)
    assert r["ok"] and r["claims"]["exp"] == now + 30 * 86400
    # next run, offline: the kept renewed key is used, not the expired one from the secret
    monkeypatch.setattr(LIC, "activate", lambda *a: {"error": "offline"})
    r = LIC.current(old)
    assert r["ok"], r


def test_expired_key_without_subscription_stays_expired(server, machine):
    import time
    now = int(time.time())
    old = _token(server, {"sub": "cus_2", "jti": "plainexpired1", "iat": now - 40 * 86400, "exp": now - 60})
    r = LIC.current(old)
    assert not r["ok"] and r["reason"] == "expired"

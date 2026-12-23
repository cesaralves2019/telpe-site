"""The corpus: SQL that is not ours, downloaded and never copied here, and the pass rate the demo page shows."""
import json
import os
import re
import subprocess
import sys
import textwrap

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(ROOT, "corpus"))
import run as C  # noqa: E402
import shiftproof as S  # noqa: E402

RESULTS = json.load(open(os.path.join(ROOT, "corpus", "results.json"), encoding="utf-8"))


def test_every_source_is_pinned_and_has_a_licence():
    for s in json.load(open(os.path.join(ROOT, "corpus", "sources.json"), encoding="utf-8")):
        assert re.fullmatch(r"[0-9a-f]{64}", s["sha256"]) and s["url"].startswith("https://") and s["license"]


def test_no_query_of_others_is_in_the_repository():
    assert sorted(f for f in os.listdir(os.path.join(ROOT, "corpus")) if not f.startswith("__")) == ["results.json", "run.py", "sources.json"]


def test_the_outcome_of_a_query():
    # a refusal counts as a refusal even when the rows would have matched
    assert C.outcome([("x", "error")], True) == "refused"
    assert C.outcome([("x", "warning")], True) == "same"
    assert C.outcome([("x", "warning")], False) == "warned"
    assert C.outcome([("x", "fixed")], False) == "silent"


def test_rows_are_compared_without_their_order():
    assert C.same([(1.0, "a"), (2.0, None)], [(2.0, None), (1.0, "a")])
    assert not C.same([(1.0,)], [(1.01,)]) and not C.same([(1.0,)], [(1.0,), (1.0,)])


def test_the_results_add_up_and_list_every_failure():
    assert RESULTS["routes"]
    for r in RESULTS["routes"]:
        assert r["same"] + r["refused"] + r["warned"] + r["silent"] == r["queries"]
        assert len(r["failures"]) == r["queries"] - r["same"]
        assert r["level"] == S.level(r["from"], r["to"]) != "experimental"
        assert all(f["why"] or f["codes"] for f in r["failures"])


def test_ci_publishes_the_results_when_main_moved_meanwhile(tmp_path):
    ci = open(os.path.join(ROOT, "..", ".github", "workflows", "shiftproof-live.yml"), encoding="utf-8").read()
    steps = re.findall(r"- name: Publish the (?:proof|results)\n.*?run: \|\n((?: {10}[^\n]*\n?)+)", ci, re.S)
    assert len(steps) == 2
    # a CI machine: no name or e-mail configured anywhere, and none guessed from the host
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.useConfigOnly", "GIT_CONFIG_VALUE_0": "true"}

    def sh(script, cwd):
        done = subprocess.run(["bash", "-e", "-c", script], cwd=cwd, env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr

    who = "git -c user.name=t -c user.email=t@example.com commit -qm"
    sh(f"git init -q --bare -b main hub; git clone -q hub a; cd a; git checkout -q -b main; mkdir -p shiftproof/demo shiftproof/corpus; "
       f"echo 1 > shiftproof/demo/proof.json; echo 1 > shiftproof/corpus/results.json; git add .; {who} one; git push -q origin main; "
       "cd ..; git clone -q hub b; git clone -q hub c", tmp_path)
    for step, clone, file in zip(steps, "bc", ("demo/proof.json", "corpus/results.json")):
        # while the job runs, someone else pushes, and so does another run of the same job
        sh(f"git pull -q origin main; echo {clone} >> other; echo 3 > shiftproof/{file}; git add .; {who} other; git push -q origin main", tmp_path / "a")
        sh(f"echo 2 > shiftproof/{file}", tmp_path / clone)
        sh(textwrap.dedent(step).replace("${{ github.run_id }}", "1"), tmp_path / clone)
        sh(f"git pull -q origin main; grep -q 2 shiftproof/{file}; grep -q {clone} other", tmp_path / "a")

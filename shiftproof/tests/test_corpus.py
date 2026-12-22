"""The corpus: SQL that is not ours, downloaded and never copied here, and the pass rate the demo page shows."""
import json
import os
import re
import sys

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

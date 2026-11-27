"""The corpus baseline rules (`corpus.compare`, `corpus.record`,
`corpus.selected_suites`); these run without ``--corpus``."""

from __future__ import annotations

import pytest

from . import corpus


def _entry(parse=None, **modules):
    return {"parse": parse, "modules": modules}


def test_unchanged_known_failure_is_known():
    assert corpus.compare(_entry(top="error"), _entry(top="error")) == ([], ["top: error"], [])


def test_worse_outcome_is_a_regression():
    regressions, _, _ = corpus.compare(_entry(top="error"), _entry(top="timeout"))
    assert regressions == ["top: error -> timeout"]
    regressions, _, _ = corpus.compare(_entry(top="agree"), _entry(top="mismatch"))
    assert regressions == ["top: agree -> mismatch"]


def test_better_outcome_is_an_improvement():
    assert corpus.compare(_entry(top="mismatch"), _entry(top="agree")) == ([], [], ["top: mismatch -> agree"])
    assert corpus.compare(_entry(parse="x"), _entry(top="agree")) == ([], [], ["parses now"])


def test_parse_failure_is_a_regression_only_when_it_used_to_parse():
    regressions, _, _ = corpus.compare(_entry(top="agree"), _entry(parse="Unexpected"))
    assert regressions == ["no longer parses: Unexpected"]
    assert corpus.compare(_entry(parse="a"), _entry(parse="b")) == ([], ["parse error: b"], [])


def test_new_file_fails_only_on_engine_bugs():
    assert corpus.compare(None, _entry(top="error")) == ([], ["top: error"], [])
    assert corpus.compare(None, _entry(top="engine-error"))[0] == ["top: engine-error (new)"]
    assert corpus.compare(None, _entry(top="agree")) == ([], [], [])


def test_missing_module_is_a_regression():
    regressions, _, _ = corpus.compare(_entry(top="agree", sub="agree"), _entry(top="agree"))
    assert regressions == ["sub: agree -> missing"]


def test_record_keeps_the_worst_outcome_per_module():
    results = [{"module": "top", "outcome": "agree"}, {"module": "top", "outcome": "mismatch"}]
    assert corpus.record({"f.sv": "boom"}, results) == {"parse": "boom", "modules": {"top": "mismatch"}}


def test_selected_suites():
    assert corpus.selected_suites(None) == []
    assert corpus.selected_suites(["all"]) == ["sv-tests", "ivtest"]
    assert corpus.selected_suites(["ivtest,sv-tests", "ivtest"]) == ["ivtest", "sv-tests"]
    with pytest.raises(ValueError, match="unknown suite"):
        corpus.selected_suites(["nope"])


def test_gold_results():
    base = {**_entry(top="agree"), "gold": {"reference": True, "vm": False}}
    now = {**_entry(top="agree"), "gold": {"reference": False, "vm": True}}
    regressions, known, improved = corpus.compare(base, now)
    assert regressions == ["gold: reference no longer passes"]
    assert improved == ["gold: vm passes now"]
    assert known == ["gold fails on reference"]
    # (A gold failure the baseline does not know is a finding, not a regression.)
    assert corpus.compare(_entry(top="agree"), {**_entry(top="agree"), "gold": {"vm": False}})[0] == []
    rec = corpus.record({}, [{"module": "top", "outcome": "agree", "gold": {"reference": True}}])
    assert rec["gold"] == {"reference": True}

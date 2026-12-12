"""Positive and negative tests for the grader.

Every rule in evals/grader.py gets at least one case that MUST pass and one
that MUST fail. The failure cases matter more: a grader that says yes to
everything would look great on the accuracy numbers and mean nothing.
"""

from __future__ import annotations

import pytest

from evals.grader import explain, rows_equal

# ---------------------------------------------------------------- must PASS
PASS_CASES = [
    ("identical single row", [{"c": 9850}], [{"c": 9850}]),
    ("column alias differs", [{"count": 9850}], [{"cnt": 9850}]),
    ("two columns renamed", [{"a": "华东", "b": 100}], [{"region": "华东", "total": 100}]),
    ("two columns swapped order", [{"a": 100, "b": "华东"}], [{"region": "华东", "total": 100}]),
    ("row order irrelevant",
     [{"m": "2026-10", "t": 1}, {"m": "2026-09", "t": 2}],
     [{"month": "2026-09", "total": 2}, {"month": "2026-10", "total": 1}]),
    ("float summation drift",
     [{"t": 992161.1299999995}], [{"t": 992161.13}]),
    ("int vs float", [{"t": 100}], [{"t": 100.00}]),
    ("text case and spaces", [{"c": "  APP "}], [{"c": "app"}]),
    ("null equals null", [{"c": None}], [{"c": None}]),
    ("both empty", [], []),
    ("decimal and float", [{"t": 12.345}], [{"t": 12.35}]),
]

# ---------------------------------------------------------------- must FAIL
FAIL_CASES = [
    ("value off by one", [{"c": 9851}], [{"c": 9850}]),
    ("value off by 10k (S06 shape)", [{"c": 5100000}], [{"c": 5086250}]),
    ("row count differs", [{"c": 1}, {"c": 2}], [{"c": 1}]),
    ("duplicate row is not one row", [{"c": 1}, {"c": 1}], [{"c": 1}]),
    ("column count differs", [{"c": 1, "d": 2}], [{"c": 1}]),
    ("different group label", [{"region": "华东", "t": 10}], [{"region": "华北", "t": 10}]),
    ("null vs zero", [{"c": None}], [{"c": 0}]),
    ("null vs empty string", [{"c": None}], [{"c": ""}]),
    ("wrong month same value", [{"m": "2026-09", "t": 5}], [{"m": "2026-10", "t": 5}]),
    ("empty actual", [], [{"c": 1}]),
    ("empty gold non-empty actual", [{"c": 1}], []),
    ("sign matters", [{"t": -100}], [{"t": 100}]),
    ("too many rows", [{"c": 1}, {"c": 2}, {"c": 3}], [{"c": 1}, {"c": 2}]),
]


@pytest.mark.parametrize("name,actual,gold", PASS_CASES)
def test_must_pass(name, actual, gold):
    assert rows_equal(actual, gold) is True, name


@pytest.mark.parametrize("name,actual,gold", FAIL_CASES)
def test_must_fail(name, actual, gold):
    assert rows_equal(actual, gold) is False, name


def test_explain_reports_shape_on_mismatch():
    d = explain([{"a": 1}], [{"b": 1, "c": 2}])
    assert d["equal"] is False
    assert d["cols_actual"] == 1 and d["cols_gold"] == 2
    assert d["rows_actual"] == 1 and d["rows_gold"] == 1


def test_wide_rename_beyond_limit_is_rejected_not_guessed():
    """Permutation search is capped; beyond it we refuse rather than guess."""
    gold = [{c: i for i, c in enumerate("abcde")}]
    actual = [{c: i for i, c in enumerate("vwxyz")}]
    assert rows_equal(actual, gold) is False

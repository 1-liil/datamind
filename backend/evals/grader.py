"""Grader specification and its positive/negative tests.

This module is the single place that defines what counts as "the same answer".
The ablation scripts import `rows_equal` from here, so the rule cannot drift
between experiments.

Rules, in the order they are applied:

1. SHAPE      Row count and column count must match exactly. A different number
              of rows is a wrong answer even if the values are a subset.
2. COLUMN NAMES
              If the actual columns are a superset of the gold columns, rows are
              aligned BY NAME. Renamed aliases (`AS cnt` vs `AS count`) are then
              compared by trying positional permutations, because an alias is
              presentation, not meaning.
3. ROW ORDER  Order is IGNORED: results are compared as multisets. A question
              that demands a specific order must be checked separately by the
              caller, not silently enforced here.
4. DUPLICATES Multiset comparison means a duplicated row breaks equality
              (two identical rows != one row), which is the intended behaviour
              for GROUP BY results.
5. VALUES     Numbers compare at 0.01 absolute tolerance. This absorbs float
              summation drift (Postgres SUM over floats yields 992161.1299999995
              for a true 992161.13) without hiding a real difference.
6. TEXT       Case-insensitive, trimmed.
7. NULL       NULL equals NULL. NULL does not equal 0 or "".
8. UNITS      No implicit conversion. If a report says 万元 the caller must not
              pass it here as a plain number; unit handling belongs to the
              report-level evidence checker, not to row comparison.

Known limit: column renaming is only resolved for <= 4 columns (permutation
search is factorial). Above that, names must match.
"""

from __future__ import annotations

import itertools
from decimal import Decimal

MAX_PERMUTED_COLUMNS = 4


def _cell(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return ("bool", v)
    if isinstance(v, (int, float, Decimal)):
        # Do NOT quantize here. Quantizing makes rounding do the tolerance
        # comparison on its behalf: 12.345 -> 12.34 (banker's rounding) while
        # 12.35 -> 12.35, so two values 0.005 apart compared unequal, and two
        # values 0.0049 apart could land in different buckets. Numbers are
        # normalised here and compared with an explicit tolerance below.
        return Decimal(str(v))
    return str(v).strip().lower()


ABS_TOL = Decimal("0.01")


def _num_eq(a, b) -> bool:
    if isinstance(a, Decimal) and isinstance(b, Decimal):
        return abs(a - b) <= ABS_TOL
    return a == b


def _tuples_equal(x: tuple, y: tuple) -> bool:
    return len(x) == len(y) and all(_num_eq(a, b) for a, b in zip(x, y))


def _row(row: dict, cols: list[str]) -> tuple:
    return tuple(_cell(row.get(c)) for c in cols)


def _multisets_equal(xs: list[tuple], ys: list[tuple]) -> bool:
    """Multiset equality with numeric tolerance.

    Comparing sorted tuples directly would require exact equality, so a real
    float drift (992161.1299999995 vs 992161.13) would fail. Matching greedily
    one-to-one keeps duplicates meaningful while allowing the tolerance.
    """
    if len(xs) != len(ys):
        return False
    remaining = list(ys)
    for x in sorted(xs, key=lambda t: str(t)):
        for i, y in enumerate(remaining):
            if _tuples_equal(x, y):
                remaining.pop(i)
                break
        else:
            return False
    return not remaining


def _multiset(rows: list[dict], cols: list[str]) -> list[tuple]:
    return sorted(_row(r, cols) for r in rows)


def _multiset_positional(rows: list[dict]) -> list[tuple]:
    return sorted(tuple(_cell(v) for v in r.values()) for r in rows)


def rows_equal(actual: list[dict], gold: list[dict]) -> bool:
    """True only when `actual` answers the same question as `gold`."""
    if not actual or not gold:
        return not actual and not gold

    # 1. shape
    if len(actual) != len(gold):
        return False
    acols, gcols = list(actual[0].keys()), list(gold[0].keys())
    if len(acols) != len(gcols):
        return False
    if any(set(r) != set(acols) for r in actual):
        return False
    if any(set(r) != set(gcols) for r in gold):
        return False

    # 2. names line up -> compare by name (most precise)
    if set(gcols).issubset(set(acols)):
        return _multisets_equal(_multiset(actual, gcols), _multiset(gold, gcols))

    # 2b. renamed columns -> positional permutation search
    if len(gcols) > MAX_PERMUTED_COLUMNS:
        return False
    gold_ms = _multiset(gold, gcols)
    actual_ms = _multiset_positional(actual)
    for perm in itertools.permutations(range(len(gcols))):
        reordered = [tuple(r[i] for i in perm) for r in actual_ms]
        if _multisets_equal(reordered, gold_ms):
            return True
    return False


def explain(actual: list[dict], gold: list[dict]) -> dict:
    """Diagnostics for a failed comparison, used in reports."""
    return {
        "rows_actual": len(actual) if actual else 0,
        "rows_gold": len(gold) if gold else 0,
        "cols_actual": len(actual[0]) if actual else 0,
        "cols_gold": len(gold[0]) if gold else 0,
        "actual_cols": list(actual[0].keys()) if actual else [],
        "gold_cols": list(gold[0].keys()) if gold else [],
        "equal": rows_equal(actual, gold),
    }

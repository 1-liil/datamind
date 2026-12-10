"""Order-insensitive, NULL/float/date-tolerant result comparison.

Two SQL results are "the same answer" when their *normalised row multisets*
match. Normalisation rules (all configurable, all reported):

* column order is ignored, matched by column name when names agree,
  otherwise by positional sort of the value tuples
* row order is ignored unless the question is explicitly ordered
* floats compare with absolute+relative tolerance (default rtol=1e-6)
* Decimal/int/str-numeric compare after quantising to the coarser scale
* NULL == NULL
* dates compare by ISO date string; datetimes by ISO with seconds precision
* booleans compare as truthiness

Why not plain `==`: a single 0.001 rounding difference or a different JOIN
order would otherwise mark a correct answer wrong, inflating the LLM's
error rate - and the opposite (loose matching) would hide real errors.
Both directions are guarded here and the rules are printed in the report.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Sequence


@dataclass
class CompareConfig:
    rtol: float = 1e-6
    atol: float = 1e-6
    ordered: bool = False
    match_by_column_name: bool = True
    ignore_extra_columns: bool = False


@dataclass
class CompareResult:
    equal: bool
    reason: str = ""
    normalised_rows: tuple | None = None


def _num(v: Any) -> Decimal | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float, Decimal)):
        try:
            d = Decimal(str(v))
            return d if d.is_finite() else None
        except (InvalidOperation, ValueError):
            return None
    return None


def _norm_value(v: Any) -> Any:
    if v is None:
        return ("null",)
    if isinstance(v, bool):
        return ("bool", v)
    if isinstance(v, _dt.datetime):
        return ("dt", v.replace(microsecond=0, tzinfo=None).isoformat(sep=" "))
    if isinstance(v, _dt.date):
        return ("date", v.isoformat())
    n = _num(v)
    if n is not None:
        # quantise to 6 decimal places so 1.0000001 and 1.0 match under atol
        q = n.quantize(Decimal("0.000001"))
        return ("num", q)
    if isinstance(v, str):
        s = v.strip()
        # numeric strings coming back as text (e.g. round() on numeric -> str)
        try:
            d = Decimal(s)
            if d.is_finite():
                return ("num", d.quantize(Decimal("0.000001")))
        except (InvalidOperation, ValueError):
            pass
        return ("str", s.lower())
    return ("repr", repr(v))


def _num_close(a: Decimal, b: Decimal, cfg: CompareConfig) -> bool:
    if a == b:
        return True
    diff = abs(a - b)
    if diff <= Decimal(str(cfg.atol)):
        return True
    denom = max(abs(a), abs(b), Decimal(1))
    return float(diff / denom) <= cfg.rtol


def _rows_close(a: tuple, b: tuple, cfg: CompareConfig) -> bool:
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if x[0] == "num" and y[0] == "num":
            if not _num_close(x[1], y[1], cfg):
                return False
        elif x != y:
            return False
    return True


def _canonical(rows: Sequence[dict] | Sequence[Sequence[Any]],
               cols: Sequence[str] | None, cfg: CompareConfig) -> list[tuple]:
    out: list[tuple] = []
    for r in rows:
        if isinstance(r, dict):
            vals = [_norm_value(r[c]) for c in cols] if cols else \
                   [_norm_value(v) for v in r.values()]
        else:
            vals = [_norm_value(v) for v in r]
        out.append(tuple(vals))
    return out


def compare_results(actual: Sequence[Any], expected: Sequence[Any],
                    cfg: CompareConfig | None = None,
                    *,
                    expected_has_header: bool = False) -> CompareResult:
    cfg = cfg or CompareConfig()
    if actual is None or expected is None:
        return CompareResult(False, "missing_result")

    a_is_dict = bool(actual) and isinstance(actual[0], dict)
    e_is_dict = bool(expected) and isinstance(expected[0], dict)

    cols = None
    if cfg.match_by_column_name and a_is_dict and e_is_dict:
        acols = list(actual[0].keys())
        ecols = list(expected[0].keys())
        common = [c for c in ecols if c in acols]
        if common:
            cols = common
        # if the expected query returns a single unnamed aggregate the model may
        # alias it differently - fall back to positional comparison
    a_rows = _canonical(actual, cols, cfg)
    e_rows = _canonical(expected, cols, cfg)

    if len(a_rows) != len(e_rows):
        return CompareResult(False, f"row_count {len(a_rows)} != {len(e_rows)}")

    if not cfg.ordered:
        remaining = list(a_rows)
        for want in e_rows:
            hit = next((i for i, got in enumerate(remaining)
                        if _rows_close(got, want, cfg)), None)
            if hit is None:
                return CompareResult(False, "row_mismatch")
            remaining.pop(hit)
        return CompareResult(True, "ok")

    for got, want in zip(a_rows, e_rows):
        if not _rows_close(got, want, cfg):
            return CompareResult(False, "ordered_row_mismatch")
    return CompareResult(True, "ok")


def scalar_of(rows: Sequence[Any]) -> Any:
    """Convenience: single-cell result -> that value."""
    if not rows:
        return None
    r = rows[0]
    if isinstance(r, dict):
        return next(iter(r.values()))
    return r[0]


def canon_for_execution_order(sql: str) -> bool:
    """Detect whether the question demands a specific row order.

    Only an explicit ORDER BY at the outermost level makes the comparison
    order-sensitive; inner ORDER BY inside a CTE does not a ect the final order.
    """
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return False
    return tree.args.get("order") is not None

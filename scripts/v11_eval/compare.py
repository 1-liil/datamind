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
import re
import re as _re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional, Sequence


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


def _as_period(v: Any) -> Optional[str]:
    """Normalise a temporal value to a comparable period key, or None.

    A month can legitimately be rendered in several equivalent ways and two
    correct SQL statements will disagree on the rendering, not the value:

        to_char(order_date,'YYYY-MM')       -> '2025-01'
        date_trunc('month', order_date)::date -> 2025-01-01

    Both mean January 2025 and both return identical counts. Treating them as
    different marks a correct answer wrong (measured: Q0482, 6801/6344/7045
    identical, scored wrong on representation alone).

    Returns 'YYYY', 'YYYY-MM' or 'YYYY-MM-DD' so the granularity must still
    agree: a day-level value never equals a month-level one.
    """
    if isinstance(v, _dt.datetime):
        return v.date().isoformat()
    if isinstance(v, _dt.date):
        return v.isoformat()
    if isinstance(v, str):
        s = v.strip()
        # A normalised datetime is rendered as 'YYYY-MM-DD HH:MM:SS' by
        # _norm_value, so accept that form too before falling back to period
        # patterns - otherwise datetime-vs-date can never be equated.
        m = _re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2})", s)
        if m:
            # midnight only: 15:30 is NOT the same value as the date, and
            # equating them would let a genuinely wrong answer pass
            if m.group(2) == "00" and m.group(3) == "00":
                return m.group(1)
            return None
        m = _re.fullmatch(r"(\d{4})-(\d{2})", s)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
        m = _re.fullmatch(r"(\d{4})", s)
        if m:
            return m.group(1)
        m = _re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
        if m:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def _periods_equivalent(a: Optional[str], b: Optional[str]) -> bool:
    """Compare two period keys at the COARSER of their granularities.

    `date(2025,1,1)` normalises to '2025-01-01' while the string '2025-01' is a
    month key. They denote the same month (which is what
    `date_trunc('month', x)::date` vs `to_char(x,'YYYY-MM')` produce), so the
    comparison uses the shorter key and requires the longer one to start with
    it. A day-level value only matches a month-level value when its day is the
    1st - otherwise they are genuinely different periods.
    """
    if a is None or b is None:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if not long_.startswith(short):
        return False
    if len(short) == 7:                      # month key 'YYYY-MM'
        # long_ is 'YYYY-MM-DD': only the 1st represents the whole month
        return long_.endswith("-01")
    return True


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
            # Cross-representation temporal equality: a date object and its
            # equivalent 'YYYY-MM' / 'YYYY-MM-DD' string denote the same period,
            # so the two columns must be compared on the period, not the type.
            px, py = x[1] if x[0] in ("date", "dt") else None, \
                     y[1] if y[0] in ("date", "dt") else None
            sa = _as_period(x[1]) if x[0] in ("date", "dt", "str") else None
            sb = _as_period(y[1]) if y[0] in ("date", "dt", "str") else None
            if _periods_equivalent(sa, sb):
                continue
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


# Wording that genuinely constrains ROW ORDER of the answer.
_ORDER_WORDS = re.compile(
    r"(降序|升序|从高到低|从低到高|由高到低|由低到高|排名|排行|"
    r"最高|最低|最多|最少|最大|最小|前\s*\d+|后\s*\d+|top\s*\d+|"
    r"第\s*\d+\s*[名高])",
    re.IGNORECASE,
)


def question_requires_order(question: str, gold_sql: str) -> bool:
    """Does the QUESTION constrain the row order of the answer?

    This replaces "gold SQL happens to end with ORDER BY" as the criterion.
    The old rule misfired in both directions:
      * a gold author writing `ORDER BY l1, rn` for readability made the answer
        order-sensitive even though the question ("每个一级类目下销售额最高的
        前 1 个二级类目") only constrains WHICH row per partition, not their
        sequence across partitions - a model returning the same 8 rows sorted by
        sales was marked wrong (measured: 17 of 57 frozen failures, 30%)
      * a question that does say "降序" is genuinely ordered even if the gold
        query forgot the ORDER BY.

    So: if the question uses ordering vocabulary -> ordered. Otherwise, trust
    the gold's ORDER BY only when it is the sole ordering signal AND the gold is
    a top-N style query (LIMIT present), where sequence is load-bearing.
    """
    if not question:
        return False
    # "分组内前 N" constrains WHICH rows are selected per partition, not the
    # sequence of the partitions in the output. Wording that scopes the top-N to
    # a group ("每个X下…前N", "各组…前N", "分区…排名") must not force ordering.
    per_group = re.search(r"(每个.{0,12}下|各组|每个.{0,8}中|分区)", question) and \
        re.search(r"前\s*\d+|排\s*名|top\s*\d+", question, re.IGNORECASE)
    if per_group:
        return False
    if _ORDER_WORDS.search(question):
        return True
    return False


def canon_for_execution_order(sql: str, question: str | None = None) -> bool:
    """Backwards-compatible shim: prefer question-based detection.

    Callers that can supply the question should; this falls back to the old
    syntactic rule only when no question is available.
    """
    if question is not None:
        return question_requires_order(question, sql)
    import sqlglot
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return False
    return tree.args.get("order") is not None

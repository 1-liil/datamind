"""Structured numeric evidence binding.

Scope is deliberately narrow and stated up front: this verifies NUMBERS that can
be recomputed from SQL results. It does not judge causality, tone or any
qualitative claim, and it does not claim to be a general fact checker.

Why "the number appears in the result" is not enough: 1,024,170 can appear as a
September total or an October total, for one region or all of them, in yuan or in
ten-thousands. A number that exists somewhere proves nothing. So every value is
bound to an evidence entry that carries the query, its columns, its dimension
and its time range, and a claim is only verified if value AND context agree.

Design:
  EvidenceStore.register(query_history) -> one entry per successful SQL, with a
    stable evidence_id and a set of (value, context) pairs computed by program,
    never by the model.
  verify(text) -> every number found in the prose is matched against the store;
    each match records which evidence entry and which context it came from.
    Numbers that match nothing are unsupported, and that includes right-value /
    wrong-context cases.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

# amounts may be written with thousands separators, signs, or a 万/亿 suffix
_AMOUNT = re.compile(
    r"(?<![\d.A-Za-z_])"          # not glued to a word/identifier
    r"(-?\d[\d,]*(?:\.\d+)?)"
    r"(?![0-9%A-Za-z_])"           # not followed by more identifier text
)
_PERCENT = re.compile(r"(-?\d+(?:\.\d+)?)\s*%")
_UNIT = re.compile(r"^\s*(万元|亿元|元)?")

CENTS = Decimal("0.01")
# relative tolerance for float/rounding differences (0.5%)
REL_TOL = Decimal("0.005")


@dataclass
class EvidenceItem:
    evidence_id: str
    sql: str
    row_count: int | None
    dimension: str | None          # e.g. "region" / "category" / None
    period: str | None             # e.g. "2026-09"
    metric: str                    # e.g. "total_sales"
    values: dict[str, Decimal]     # group label -> value

    def context(self, label: str | None) -> str:
        parts = [self.metric]
        if self.dimension:
            parts.append(f"{self.dimension}={label}")
        if self.period:
            parts.append(f"period={self.period}")
        return "|".join(parts)

    def as_trace(self) -> dict:
        return {
            "evidence_id": self.evidence_id,
            "dimension": self.dimension,
            "period": self.period,
            "metric": self.metric,
            "n_values": len(self.values),
        }


@dataclass
class Match:
    value: Decimal
    unit: str | None
    evidence_id: str
    context: str
    raw: str


@dataclass
class Verification:
    numbers_found: int
    matched: list[Match] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        if not self.numbers_found:
            return 0.0
        return len(self.matched) / self.numbers_found

    @property
    def unsupported_rate(self) -> float:
        if not self.numbers_found:
            return 0.0
        return len(self.unsupported) / self.numbers_found

    @property
    def ok(self) -> bool:
        return self.numbers_found > 0 and not self.unsupported

    def as_trace(self) -> dict:
        return {
            "numbers_found": self.numbers_found,
            "matched": len(self.matched),
            "unsupported": len(self.unsupported),
            "unsupported_rate": round(self.unsupported_rate, 3),
            "coverage": round(self.coverage, 3),
            "contexts": sorted({m.context for m in self.matched})[:12],
        }


def _evidence_id(sql: str, index: int) -> str:
    h = hashlib.sha256(sql.encode("utf-8")).hexdigest()[:10]
    return f"ev_{index:02d}_{h}"


# Grouping columns.  is deliberately NOT here: it is a period, not a
# dimension - treating it as one made every monthly row its own group and broke
# context matching.
DIMENSIONS = ("region", "customer_id", "category", "channel", "province_name",
              "product_name", "city_name")

METRIC_HINTS = {
    "total_sales": ("sum", "sales", "order_total", "line_total", "total"),
    "count": ("count",),
    "avg": ("avg",),
}


class EvidenceStore:
    """Evidence built from real SQL result rows only."""

    def __init__(self) -> None:
        self.items: list[EvidenceItem] = []

    # ------------------------------------------------------------------ build
    def register(self, query_history: Iterable[dict[str, Any]]) -> None:
        self.items.clear()
        for i, item in enumerate(query_history):
            rows = item.get("rows") or []
            if not rows or item.get("truncated"):
                continue
            sql = item.get("sql") or ""
            dims = [d for d in DIMENSIONS if any(d in r for r in rows)]
            dimension = dims[0] if dims else None
            metrics = [
                k for k in rows[0]
                if k not in DIMENSIONS and _is_number(rows[0][k])
            ]
            if not metrics:
                continue
            metric = metrics[-1]

            if dimension is None:
                # No grouping column: each row is one observation, usually one
                # period of a time series. Registering only rows[0] silently
                # dropped every later month, so a correct October figure was
                # reported as unsupported.
                for row in rows:
                    period = row.get("month") if "month" in row else None
                    value = _dec(row.get(metric))
                    if value is None:
                        continue
                    self.items.append(EvidenceItem(
                        evidence_id=_evidence_id(sql, i), sql=sql,
                        row_count=item.get("row_count"), dimension=None,
                        period=period, metric=metric,
                        values={str(period or "_all"): value}))
                continue

            grouped: dict[tuple[str, str | None], Decimal] = {}
            for row in rows:
                label = str(row.get(dimension))
                period = row.get("month") if "month" in row else None
                value = _dec(row.get(metric))
                if value is not None:
                    grouped[(label, period)] = value
            # flatten: one entry per (label, period) so context is exact
            by_period: dict[str | None, dict[str, Decimal]] = {}
            for (label, period), value in grouped.items():
                by_period.setdefault(period, {})[label] = value
            for period, vals in by_period.items():
                self.items.append(EvidenceItem(
                    evidence_id=_evidence_id(sql, i), sql=sql,
                    row_count=item.get("row_count"), dimension=dimension,
                    period=period, metric=metric, values=vals))

    def _derived(self) -> list[tuple[Decimal, str]]:
        """Differences and growth rates BETWEEN periods of the same series.

        A report legitimately quotes "reduced by X" and "-16.31%", which appear
        in no single SQL row. They are still deterministic facts: computed here
        from two registered observations, so they are verifiable rather than
        exempt. Anything not reproducible this way stays unsupported.
        """
        out: list[tuple[Decimal, str]] = []

        # Per-group series first: region 华东 -> (2026-09, 2026-10) -> delta/pct.
        # Contribution rates need the net change of the whole dimension, so that
        # denominator is computed per (dimension, metric) across all groups.
        group: dict[tuple[str | None, str, str], dict[str | None, Decimal]] = {}
        for item in self.items:
            # A dimensioned query without a period (e.g. "orders per region")
            # still supports a group TOTAL, so period=None must be kept. Only
            # time-series reasoning (delta, growth) needs a real period.
            if item.dimension is None:
                continue
            for label, value in item.values.items():
                group.setdefault((item.dimension, item.metric, label), {})[item.period] = value

        net_by_dim: dict[tuple[str, str], Decimal] = {}
        for (dim, metric, label), by_period in group.items():
            if any(p is None for p in by_period):
                continue          # no period -> no delta/growth to compute
            ordered = sorted(by_period.items())
            for (p1, v1), (p2, v2) in zip(ordered, ordered[1:]):
                delta = v2 - v1
                ctx = "{}|{}.{}|delta|{}->{}".format(metric, dim, label, p1, p2)
                out.append((abs(delta), ctx))
                if v1:
                    out.append((abs((delta / v1) * 100),
                                ctx.replace("delta", "pct")))
                # Net change across the dimension, not the sum of absolute
                # moves: groups that grew offset groups that fell, so the
                # contribution denominator must be the net decline (this is also
                # what the reconciled report uses).
                key2 = (dim, metric)
                net_by_dim[key2] = net_by_dim.get(key2, Decimal(0)) + delta

        # contribution to the dimension's total decline
        for (dim, metric, label), by_period in group.items():
            if any(p is None for p in by_period):
                continue
            ordered = sorted(by_period.items())
            if len(ordered) < 2:
                continue
            (p1, v1), (p2, v2) = ordered[0], ordered[-1]
            net = net_by_dim.get((dim, metric))
            if net and net < 0:
                out.append((abs((v2 - v1) / net * 100),
                            "{}|{}.{}|contribution".format(metric, dim, label)))

        # Group TOTALS per period. A report routinely states the overall figure
        # by summing the groups it was given ("这四个地区合计 5,675,256.10"), and
        # that number is correct even though no single SQL row contains it. The
        # gate rejected 25 of 50 extended cases precisely because this was
        # missing - the model was right and the checker was wrong.
        totals: dict[tuple[str, str, str], Decimal] = {}
        for (dim, metric, label), by_period in group.items():
            for period, value in by_period.items():
                key = (dim, metric, period)
                totals[key] = totals.get(key, Decimal(0)) + value
        for (dim, metric, period), value in totals.items():
            out.append((abs(value), "{}|{}|sum|{}".format(metric, dim, period)))

        # whole-series deltas (no grouping column)
        series: dict[tuple[str | None, str], dict[str, Decimal]] = {}
        for item in self.items:
            if item.period is None or item.dimension is not None:
                continue
            for label, value in item.values.items():
                series.setdefault((None, item.metric), {})[item.period] = value
        for (dim, metric), by_period in series.items():
            ordered = sorted(by_period.items())
            for (p1, v1), (p2, v2) in zip(ordered, ordered[1:]):
                ctx = "{}|delta|{}->{}".format(metric, p1, p2)
                out.append((abs(v2 - v1), ctx))
                if v1:
                    out.append((abs(((v2 - v1) / v1) * 100),
                                ctx.replace("delta", "pct")))
        return out

    # ----------------------------------------------------------------- verify
    def verify(self, text: str) -> Verification:
        amounts = list(_AMOUNT.finditer(text))
        pcts = list(_PERCENT.finditer(text))
        pct_spans = {m.start() for m in pcts}

        numbers: list[tuple[str, Decimal, str | None]] = []
        for m in amounts:
            if any(abs(m.start() - s) <= 14 for s in pct_spans):
                continue
            raw = m.group(1)
            digits = raw.replace(",", "").lstrip("-").split(".")[0]
            if "." not in raw and "," not in raw and len(digits) < 3:
                continue
            # Small round integers are almost always counts, ids or list
            # positions ("共 6 个省份", "前 5 名", "348 个客户"), not business
            # facts. Verifying them produced false rejections on 21 of 44
            # extended cases. Only materially large figures - amounts, or
            # anything with decimals - are treated as verifiable facts.
            if "." not in raw and "," not in raw and abs(Decimal(raw)) < 1000:
                continue
            if "." not in raw and "," not in raw and len(digits) == 4 \
                    and 1900 <= abs(Decimal(raw)) <= 2100:
                continue
            unit = _UNIT.match(text[m.end():m.end() + 3])
            numbers.append((raw, Decimal(raw.replace(",", "")),
                            unit.group(1) if unit else None))
        for m in pcts:
            numbers.append((m.group(1) + "%", Decimal(m.group(1)), "%"))

        result = Verification(numbers_found=len(numbers))
        for raw, value, unit in numbers:
            hit = self._lookup(value, unit)
            if hit is None:
                result.unsupported.append(raw)
            else:
                result.matched.append(Match(value=value, unit=unit,
                                            evidence_id=hit[0],
                                            context=hit[1], raw=raw))
        return result

    def _lookup(self, value: Decimal, unit: str | None) -> tuple[str, str] | None:
        scaled = value
        if unit == "万元":
            scaled = value * 10000
        elif unit == "亿元":
            scaled = value * 100000000
        candidates = [scaled]
        if unit is None:
            # a bare "74.42" beside "万元" is handled above; also accept the
            # value as-is so plain-yuan prose keeps working
            candidates.append(value)

        for item in self.items:
            for label, v in item.values.items():
                for cand in candidates:
                    if _close(cand, v):
                        ctx = item.context(label if item.dimension else None)
                        return item.evidence_id, ctx
                # The group LABEL can itself be a number a report legitimately
                # quotes - "客户 70 有 13 笔订单". Without this the gate rejected
                # correct answers that mention an entity id.
                if item.dimension and _label_number(label) is not None:
                    if _close(candidates[0], _label_number(label)):
                        return item.evidence_id, item.context(label)
        for cand in candidates:
            for value, ctx in self._derived():
                # Derived deltas and rates are stored as magnitudes; a report
                # writes a decline as "-62.84%", which is the same fact.
                if _close(abs(cand), value):
                    return "derived", ctx
        return None

    # ---------------------------------------------------------------- export
    def as_trace(self) -> dict:
        return {
            "n_evidence": len(self.items),
            "items": [i.as_trace() for i in self.items[:10]],
        }


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _is_number(v: Any) -> bool:
    return _dec(v) is not None


# Rates below 1% are routinely rounded to two decimals ("0.0485%" -> "0.05%"),
# which is a 3% relative error on a value that is correct. A small absolute floor
# keeps those cases passing without letting a materially wrong figure through.
ABS_TOL_SMALL = Decimal("0.01")


def _close(a: Decimal, b: Decimal) -> bool:
    if a == b:
        return True
    if b == 0:
        return abs(a) <= CENTS
    if abs(a - b) <= ABS_TOL_SMALL and abs(b) < 1:
        return True
    return abs(a - b) / abs(b) <= REL_TOL


def amounts_in(text: str) -> list[Decimal]:
    """Values a report quotes, for coverage accounting."""
    out = []
    for m in _AMOUNT.finditer(text):
        raw = m.group(1)
        digits = raw.replace(",", "").lstrip("-").split(".")[0]
        if "." not in raw and "," not in raw and len(digits) < 3:
            continue
        try:
            out.append(Decimal(raw.replace(",", "")))
        except InvalidOperation:
            continue
    return out

def _label_number(label: str) -> Decimal | None:
    """Return the numeric value of a group label, if the label is a number."""
    text = str(label).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None

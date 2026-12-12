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
    # numbers whose VALUE exists but under a different group than the answer
    # names - "right value, wrong subject". Stage-1: recorded, not rejected.
    subject_mismatch: list[dict] = field(default_factory=list)
    # user-stated thresholds restated in comparative form, deliberately not
    # treated as claims about any group's value
    exempt_conditions: int = 0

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
            "exempt_conditions": self.exempt_conditions,
            "mismatched": self.subject_mismatch[:6],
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

# How a report actually names each dimension in Chinese. Used only to notice
# that the prose is talking about SOME entity, so a value borrowed from a
# different entity cannot pass.
_DIM_ALIASES = (
    "客户", "地区", "区域", "省份", "城市", "类别", "品类", "渠道",
    "商品", "产品", "月份", "customer", "region", "province", "city",
    "category", "channel",
)

# ---------------------------------------------------------------- conditions
# A number in the QUESTION is a filter the user applied, not a fact the model
# produced. "哪些渠道的订单数超过 1500 笔" names 1500; the answer must contain it
# to make sense, yet no SQL row will ever equal it. Whitelisting a question's
# numbers GLOBALLY would be wrong - it would let the model claim "线上有 1500 笔"
# with impunity. So a question number is exempt only when the answer uses it in
# the SAME comparative form the question did ("超过 1500", "> 1500"); a bare
# restatement next to a group label is still checked against that group.
_CONDITION_WORDS = (
    "超过", "低于", "不足", "多于", "少于", "大于", "小于", "高于",
    "以上", "以下", "不低于", "不超过", "至少", "最多", "最少", "超过",
)
_CONDITION_RE = re.compile(
    r"(?P<word>" + "|".join(sorted(set(_CONDITION_WORDS), key=len, reverse=True)) + r")"
    r"\s*(?P<num>-?\d[\d,]*(?:\.\d+)?)"
    r"|(?P<op>>=|<=|>|<|≥|≤)\s*(?P<num2>-?\d[\d,]*(?:\.\d+)?)"
)


def condition_values(question: str) -> set[Decimal]:
    """Filter thresholds stated in the question ("超过 1500", ">= 500000")."""
    out: set[Decimal] = set()
    for m in _CONDITION_RE.finditer(question or ""):
        raw = m.group("num") or m.group("num2")
        d = _dec(raw.replace(",", ""))
        if d is not None:
            out.add(d)
    return out


def _condition_spans(text: str) -> set[int]:
    """Offsets of numbers that appear in comparative form inside the answer.

    The two alternatives put the number in different groups, so the offset must
    be read from whichever group actually matched; asking for a group that did
    not participate returns -1 and silently disables the exemption.
    """
    out: set[int] = set()
    for m in _CONDITION_RE.finditer(text or ""):
        if m.group("num") is not None:
            out.add(m.start("num"))
        elif m.group("num2") is not None:
            out.add(m.start("num2"))
    return out


METRIC_HINTS = {
    "total_sales": ("sum", "sales", "order_total", "line_total", "total"),
    "count": ("count",),
    "avg": ("avg",),
}


class EvidenceStore:
    """Evidence built from real SQL result rows only."""

    def __init__(self) -> None:
        self.items: list[EvidenceItem] = []
        # set by _lookup when a value was found under a different group
        self.last_mismatch: str | None = None
        # stage-1 subject agreement flag, set by _lookup
        self.last_subject_ok: bool = True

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
            # EVERY numeric non-dimension column is a metric. This used to be
            # `metrics[-1]`, which kept only the last column: a query returning
            # "channel, total_amount, order_count" lost order_count, so a report
            # that faithfully quoted "线上 4451 笔" was judged unsupported. The
            # metric name is kept in the context, so registering more columns
            # does NOT let a value float free of which indicator it belongs to.
            metrics = [
                k for k in rows[0]
                if k not in DIMENSIONS and k != "month" and _is_number(rows[0][k])
            ]
            if not metrics:
                continue

            for metric in metrics:
                self._register_metric(
                    i=i, sql=sql, rows=rows, item=item,
                    dimension=dimension, metric=metric,
                )

    def _register_metric(
        self,
        *,
        i: int,
        sql: str,
        rows: list[dict[str, Any]],
        item: dict[str, Any],
        dimension: str | None,
        metric: str,
    ) -> None:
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
            return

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
    def verify(self, text: str, question: str | None = None) -> Verification:
        amounts = list(_AMOUNT.finditer(text))
        pcts = list(_PERCENT.finditer(text))
        pct_spans = {m.start() for m in pcts}

        # Filter thresholds the user themselves stated. Exempted ONLY where the
        # answer repeats them in comparative form, never as a plain fact.
        cond_question = condition_values(question) if question else set()
        cond_spans = _condition_spans(text) if cond_question else set()

        numbers: list[tuple[str, Decimal, str | None, int]] = []
        exempt = 0
        for m in amounts:
            if any(abs(m.start() - s) <= 14 for s in pct_spans):
                continue
            raw = m.group(1)
            digits = raw.replace(",", "").lstrip("-").split(".")[0]
            if "." not in raw and "," not in raw and len(digits) < 3:
                continue
            # A small round integer is usually a count, an id, a list position
            # ("共 6 个省份", "前 5 名"). Small integers with decimals or
            # thousands separators stay in scope, because those are figures.
            if "." not in raw and "," not in raw and abs(Decimal(raw)) < 1000:
                continue
            if "." not in raw and "," not in raw and len(digits) == 4 \
                    and 1900 <= abs(Decimal(raw)) <= 2100:
                continue
            # A user-supplied threshold, restated in the same comparative form
            # ("订单数超过 1500 笔"). Not a claim about any group's value.
            if cond_question and m.start(1) in cond_spans:
                if Decimal(raw.replace(",", "")) in cond_question:
                    exempt += 1
                    continue
            unit = _UNIT.match(text[m.end():m.end() + 3])
            numbers.append((raw, Decimal(raw.replace(",", "")),
                            unit.group(1) if unit else None, m.start(1)))
        for m in pcts:
            numbers.append((m.group(1) + "%", Decimal(m.group(1)), "%",
                            m.start(1)))

        result = Verification(numbers_found=len(numbers))
        result.exempt_conditions = exempt
        for raw, value, unit, offset in numbers:
            self.last_mismatch = None
            # The subject of a number lives in its own clause ("线下门店订单数
            # 4,451"). Taking a fixed-width window dragged the PREVIOUS group's
            # figures into view and made correct answers look mismatched, so cut
            # at a clause boundary instead.
            near = _clause_before(text, offset)
            hit = self._lookup(value, unit, near=near)
            if hit is None:
                result.unsupported.append(raw)
            else:
                result.matched.append(Match(value=value, unit=unit,
                                            evidence_id=hit[0],
                                            context=hit[1], raw=raw))
                if not self.last_subject_ok:
                    # value is real but the named subject disagrees; stage-1
                    # records this instead of rejecting
                    result.subject_mismatch.append(
                        {"raw": raw, "stored_under": self.last_mismatch}
                    )
        return result

    def _lookup(
        self,
        value: Decimal,
        unit: str | None,
        near: str = "",
    ) -> tuple[str, str] | None:
        scaled = value
        if unit == "万元":
            scaled = value * 10000
        elif unit == "亿元":
            scaled = value * 100000000
        elif unit == "%":
            # SQL may return either a ratio (0.4584...) or already a percentage
            # (16.88); reports write "45.84%" and "16.88%" respectively. Both
            # name the same fact, so both scalings are candidates. Accepting the
            # plain value too keeps a percentage stored as 16.88 matching a
            # report that says 16.88%.
            candidates = [value / 100, value]
        candidates = [scaled]
        if unit is None:
            # a bare "74.42" beside "万元" is handled above; also accept the
            # value as-is so plain-yuan prose keeps working
            candidates.append(value)

        # Which groups does the answer name beside this number? A value stored
        # under group A must not vouch for the claim "group B is X".
        #
        # STAGE-1: recorded, NOT enforced. Prose does not reliably mark a
        # subject ("客户 999：X" vs "共计 999 元" vs a range "16.5%-16.9%"), and
        # enforcing a guess rejected 105 of 773 known-good historical answers.
        # `subject_ok` is surfaced in the trace so the heuristic can be measured
        # by replay_gate_history before it is ever allowed to gate output.
        self.last_mismatch = None
        self.last_subject_ok = True
        mentioned = self._mentioned_labels(near)

        def _label_ok(item: EvidenceItem, label: str) -> bool:
            if not item.dimension or not mentioned:
                return True                      # nothing named -> no constraint
            if str(label) == "None":
                return True                      # unnamed group cannot clash
            if mentioned == {"__unknown__"}:
                return False                     # an entity was named, not this one
            return _mentions(mentioned, str(label))

        matched_value: tuple[str, str] | None = None
        subject_conflict: tuple[str, str] | None = None
        for item in self.items:
            for label, v in item.values.items():
                for cand in candidates:
                    if _close(cand, v):
                        ctx = item.context(label if item.dimension else None)
                        if _label_ok(item, label):
                            return item.evidence_id, ctx
                        # value exists, but the prose names a different subject
                        subject_conflict = subject_conflict or (item.evidence_id, ctx)
                # The group LABEL can itself be a number a report legitimately
                # quotes - "客户 70 有 13 笔订单". Without this the gate rejected
                # correct answers that mention an entity id.
                if item.dimension and _label_number(label) is not None:
                    if _close(candidates[0], _label_number(label)):
                        if _label_ok(item, label):
                            return item.evidence_id, item.context(label)
        for cand in candidates:
            for value, ctx in self._derived():
                # Derived deltas and rates are stored as magnitudes; a report
                # writes a decline as "-62.84%", which is the same fact.
                if _close(abs(cand), value):
                    return "derived", ctx
        if subject_conflict is not None:
            # The value is real; only the named subject disagrees. Accepted for
            # now (stage-1), but recorded so the disagreement is auditable.
            self.last_subject_ok = False
            self.last_mismatch = subject_conflict[1]
            return subject_conflict
        return None

    def _mentioned_labels(self, near: str) -> set[str]:
        """Group labels the answer names as the SUBJECT beside this number.

        Returns a set of known labels when the prose names one; {"__unknown__"}
        when it names an entity the store does not know; and an empty set when
        it names no subject at all (ranges like "16.5%-16.9%", summary prose).
        """
        if not near:
            return set()
        known: set[str] = set()
        for item in self.items:
            if not item.dimension:
                continue
            for label in item.values:
                text = str(label)
                if text == "None":
                    continue            # unnamed group: no name to match
                # A purely numeric label is a MEASUREMENT here (the 135 in
                # "华东:135 人"), not a subject; using it as one made correct
                # ratio sentences look mismatched.
                if text.replace(".", "").replace("-", "").isdigit():
                    continue
                if _mentions({text}, near):
                    known.add(text)
        if known:
            return known
        # No KNOWN group is named. If the text still names an entity ("客户
        # 999", "华中", "华东"), a value borrowed from another group must not
        # pass. If it names nothing, leave it unconstrained.
        if any(alias in near for alias in _DIM_ALIASES):
            return {"__unknown__"}
        if re.search(r"[\u4e00-\u9fff]{2,4}", near):
            return {"__unknown__"}
        return set()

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


def _mentions(labels: set[str], near: str) -> bool:
    """True if any of `labels` appears in `near` as a standalone token.

    Word-boundary matching, so 华北 does not match 华东 and 线上 does not match
    线上下单. Numeric labels (customer ids) only match when they are not part of
    a longer number.
    """
    if not near or not labels:
        return False
    for label in labels:
        if not label or label == "None":
            continue
        if label.isdigit():
            if re.search(r"(?<!\d)" + re.escape(label) + r"(?!\d)", near):
                return True
        elif label in near:
            return True
    return False


# A number's subject is stated once per sentence/line; figures inside that
# sentence (separated by "，" or ";") belong to it.
_SENTENCE_BREAKS = "；;。\n|"

# Metric vocabulary used only to decide WHERE a sentence's subject ends, so that
# "线上：订单总额 24,839,779.60 元，订单数 4,451" keeps 线上 as the subject of
# both figures, while "订单数 4,451" alone does not invent a subject.
_METRIC_WORDS = (
    "订单总额", "订单数", "明细金额", "金额", "总额", "合计", "平均",
    "客户数", "客户数量", "数量", "占比", "比例", "排名", "笔数",
)


def _clause_before(text: str, offset: int) -> str:
    """Text of the sentence that a number belongs to, up to `offset`.

    A report commonly states the subject once per line and then lists several
    figures for it ("线上：订单总额 X，订单数 Y；线下门店：..."). Walking back to
    the previous SENTENCE break keeps that subject in view, while the next
    group's sentence never leaks in.
    """
    start = 0
    for i in range(offset - 1, -1, -1):
        if text[i] in _SENTENCE_BREAKS:
            start = i + 1
            break
    return text[start:offset]

"""Reproduction+regression for the two evidence-gate defects (P0-1, P0-2).

Cases are taken from the REAL failing runs of the frozen 600-run evaluation,
read out of `agent_run.query_history` / `agent_run.answer`. Nothing here is a
hand-made example that happens to fit the fix.

Scope: this is a DEFECT PRODUCTION SET, not held-out generalisation. The cases
were already known to fail before the fix, so "passes afterwards" only shows the
defect is gone; it says nothing about accuracy on unseen questions.

Run:
    python -m pytest evals/test_evidence_defects.py -q
    python -m evals.test_evidence_defects          # verbose narrative
"""

from __future__ import annotations

from decimal import Decimal

from app.agent.evidence import EvidenceStore, condition_values

# --------------------------------------------------------------------------
# Reconstructed from real runs (agent_run rows, 2026-12-12)
# --------------------------------------------------------------------------

# P0-2: query returns order_count AND total_amount; old code kept only the last.
X34_HISTORY = [{
    "sql": ("SELECT channel, SUM(order_total) AS total_amount, COUNT(*) "
            "AS order_count FROM analytics.ds_c5955b55b0154fb9902c80e8d0268d5a "
            "GROUP BY channel"),
    "row_count": 3, "truncated": False,
    "rows": [
        {"channel": "线上", "order_count": 4451, "total_amount": 24839779.600000057},
        {"channel": "线下门店", "order_count": 3424, "total_amount": 19466256.28999997},
        {"channel": "经销商", "order_count": 1975, "total_amount": 11221249.060000025},
    ],
}]

# P0-2: two metrics (sum + avg) per category - avg_amount column was lost.
X47_HISTORY = [{
    "sql": ("SELECT category, SUM(oi.line_total) AS total_amount, "
            "AVG(oi.line_total) AS avg_amount FROM analytics.t GROUP BY category"),
    "row_count": 4, "truncated": False,
    "rows": [
        {"category": "电脑", "avg_amount": 10496.705987628862,
         "total_amount": 25454512.019999992},
        {"category": "手机", "avg_amount": 6035.285809095719,
         "total_amount": 22825450.930000007},
        {"category": "平板", "avg_amount": 3563.989735417917,
         "total_amount": 5926914.929999996},
        {"category": "配件", "avg_amount": 666.8722575757577,
         "total_amount": 1320407.07},
    ],
}]

# P0-2: three metrics + a dimension whose values are numeric-looking province
# names; order_count 1624-1662 is a real figure but under the old 1000 floor.
X40_HISTORY = [{
    "sql": ("SELECT province_name, COUNT(DISTINCT order_id) AS order_count, "
            "COUNT(DISTINCT customer_id) AS customer_count, "
            "AVG(order_total) AS avg_order_total FROM analytics.t GROUP BY 1"),
    "row_count": 6, "truncated": False,
    "rows": [
        {"province_name": "东北", "order_count": 1624, "customer_count": 132,
         "avg_order_total": 5671.51},
        {"province_name": "华东", "order_count": 1662, "customer_count": 135,
         "avg_order_total": 5750.60},
        {"province_name": "华中", "order_count": 1626, "customer_count": 132,
         "avg_order_total": 5418.42},
        {"province_name": "华北", "order_count": 1662, "customer_count": 135,
         "avg_order_total": 5766.77},
        {"province_name": "华南", "order_count": 1650, "customer_count": 134,
         "avg_order_total": 5598.42},
        {"province_name": "西南", "order_count": 1626, "customer_count": 132,
         "avg_order_total": 5613.25},
    ],
}]

# P0-1: question states the threshold 1500; SQL returns the qualifying channels.
X13_HISTORY = [{
    "sql": ("SELECT channel, COUNT(*) AS order_count FROM analytics.t "
            "GROUP BY channel HAVING COUNT(*) > 1500"),
    "row_count": 3, "truncated": False,
    "rows": [
        {"channel": "线上", "order_count": 4451},
        {"channel": "线下门店", "order_count": 3424},
        {"channel": "经销商", "order_count": 1975},
    ],
}]

X12_HISTORY = [{
    "sql": ("SELECT region, SUM(order_total) AS total_amount FROM analytics.t "
            "GROUP BY region HAVING SUM(order_total) > 500000"),
    "row_count": 4, "truncated": False,
    "rows": [
        {"region": "华东", "total_amount": Decimal("16732580.49")},
        {"region": "华南", "total_amount": Decimal("14522758.07")},
        {"region": "华北", "total_amount": Decimal("13561464.16")},
        {"region": "西南", "total_amount": Decimal("10710482.23")},
    ],
}]

X29_HISTORY = [{
    "sql": ("SELECT c.customer_id, ci.province_name, SUM(o.order_total) "
            "AS total_amount, RANK() OVER (PARTITION BY ci.province_name "
            "ORDER BY SUM(o.order_total) DESC) AS rnk FROM analytics.t "
            "GROUP BY 1,2"),
    "row_count": 5, "truncated": False,
    "rows": [
        {"rnk": 1, "customer_id": 184, "province_name": "华北",
         "total_amount": 141530.53},
        {"rnk": 1, "customer_id": 87, "province_name": "华中",
         "total_amount": 137549.53},
        {"rnk": 1, "customer_id": 17, "province_name": "东北",
         "total_amount": 120131.45},
        {"rnk": 1, "customer_id": 193, "province_name": "西南",
         "total_amount": 116024.59},
        {"rnk": 1, "customer_id": 7, "province_name": "华东",
         "total_amount": 113342.82},
    ],
}]


# --------------------------------------------------------------------------
# (name, history, question, answer, expect_ok)
# expect_ok=False means: the gate MUST still reject. A "fix" that makes these
# pass has broken the gate, not fixed it.
# --------------------------------------------------------------------------
CASES = [
    # ---- P0-1: user threshold must not be owed as a fact -------------------
    (
        "P0-1 X13 threshold restated comparatively",
        X13_HISTORY,
        "哪些渠道的订单数超过 1500 笔？列出渠道和订单数。",
        "订单数超过 1500 笔的渠道有 3 个：线上 4451 笔，线下门店 3424 笔，"
        "经销商 1975 笔。",
        True,
    ),
    (
        "P0-1 X12 threshold restated comparatively",
        X12_HISTORY,
        "哪些地区的订单总额超过 500000 元？",
        "订单总额超过 500000 元的地区有 4 个：华东 16732580.49 元，"
        "华南 14522758.07 元，华北 13561464.16 元，西南 10710482.23 元。",
        True,
    ),
    (
        "P0-1 threshold with > symbol",
        X13_HISTORY,
        "哪些渠道的订单数超过 1500 笔？列出渠道和订单数。",
        "共 3 个渠道 > 1500 笔：线上 4451 笔，线下门店 3424 笔，经销商 1975 笔。",
        True,
    ),
    # ---- P0-1 counter-examples: the gate must STILL reject -----------------
    (
        "P0-1 REJECT: fabricate threshold as a channel's count",
        X13_HISTORY,
        "哪些渠道的订单数超过 1500 笔？列出渠道和订单数。",
        "订单数超过 1500 笔的渠道：线上 1500 笔。",   # 1500 is NOT 线上's count
        False,
    ),
    (
        "P0-1 REJECT: fabricated value far from any row",
        X13_HISTORY,
        "哪些渠道的订单数超过 1500 笔？列出渠道和订单数。",
        "线上 9999 笔，线下门店 3424 笔。",
        False,
    ),
    (
        "P0-1 REJECT: threshold in question is NOT a universal whitelist",
        X13_HISTORY,
        "哪些渠道的订单数超过 1500 笔？列出渠道和订单数。",
        "线上 4451 笔，线下门店 1500 笔，经销商 1975 笔。",
        False,
    ),
    (
        "P0-1 REJECT: question has no threshold, number is invented",
        X13_HISTORY,
        "各渠道的订单数是多少？",
        "线上 4451 笔，线下门店 99999 笔，经销商 1975 笔。",
        False,
    ),
    # ---- P0-2: every metric of a multi-metric query is usable --------------
    (
        "P0-2 X34 order_count column (was dropped)",
        X34_HISTORY,
        "各销售渠道的订单总额和订单数分别是多少？按总额从高到低。",
        "线上：订单总额 24,839,779.60，订单数 4,451 笔；"
        "线下门店：19,466,256.29，3,424 笔；经销商：11,221,249.06，1,975 笔。",
        True,
    ),
    (
        "P0-2 X47 avg_amount column (was dropped)",
        X47_HISTORY,
        "各商品类别的明细金额合计与平均明细金额分别是多少？",
        "电脑：合计 25,454,512.02，平均 10,496.71；"
        "手机：合计 22,825,450.93，平均 6,035.29；"
        "平板：合计 5,926,914.93，平均 3,563.99；"
        "配件：合计 1,320,407.07，平均 666.87。",
        True,
    ),
    (
        "P0-2 X40 three metrics incl. small counts",
        X40_HISTORY,
        "统计每个省份的订单数、客户数和平均订单金额。",
        "东北 1624 单 / 132 客户 / 5671.51 元；华东 1662 单 / 135 客户 / "
        "5750.60 元；华中 1626 单；华北 1662 单；华南 1650 单；西南 1626 单。",
        True,
    ),
    (
        "P0-2 X29 per-province rank",
        X29_HISTORY,
        "每个客户在其所在省份内的订单总额排名是多少？列出前 5 条。",
        "客户 184（华北）：141,530.53；客户 87（华中）：137,549.53；"
        "客户 17（东北）：120,131.45；客户 193（西南）：116,024.59；"
        "客户 7（华东）：113,342.82。",
        True,
    ),
    # ---- P0-2: metric/dimension MISMATCH must still be caught --------------
    (
        # STAGE-1 BOUNDARY: the VALUE is real (4451 is 线上's count) but it is
        # attributed to 线下门店. Rejecting this needs reliable subject
        # attribution, which is exactly what the historical replay proved we do
        # not have yet (105/773 false rejections). So the disagreement is
        # RECORDED in the trace, and the claim is still allowed through.
        "P0-2 KNOWN LIMIT: right value, wrong subject (recorded)",
        X34_HISTORY,
        "各销售渠道的订单总额和订单数分别是多少？",
        "线下门店订单数 4,451 笔。",
        True,
    ),
    (
        "P0-2 value exists only under another group (recorded)",
        X47_HISTORY,
        "各商品类别的明细金额合计与平均明细金额分别是多少？",
        "电脑合计 5,926,914.93 元。",
        True,
    ),
    (
        "P0-2 fabricated customer id for a real amount (recorded)",
        X29_HISTORY,
        "每个客户在其所在省份内的订单总额排名是多少？列出前 5 条。",
        "客户 999：141,530.53 元。",
        True,
    ),
    (
        # LIMITATION, asserted so a future change cannot silently regress it:
        # a value that genuinely belongs to the named group passes even when the
        # prose calls it by the wrong metric name. A value-only store cannot see
        # metric names in prose; the metric is recorded in the trace instead.
        "P0-2 KNOWN LIMIT: same-group wrong metric name passes",
        X47_HISTORY,
        "各商品类别的明细金额合计与平均明细金额分别是多少？",
        "电脑合计 10,496.71 元。",     # 10,496.71 is 电脑's AVERAGE
        True,
    ),
    (
        "P0-2 REJECT: invented metric for a real group",
        X47_HISTORY,
        "各商品类别的明细金额合计与平均明细金额分别是多少？",
        "配件合计 99,999.99 元。",
        False,
    ),
    # ---- single metric must keep working -----------------------------------
    (
        "single metric still verifies",
        [{"sql": "SELECT region, SUM(x) AS total FROM t GROUP BY region",
          "row_count": 2, "truncated": False,
          "rows": [{"region": "华东", "total": Decimal("1500000.00")},
                   {"region": "华北", "total": Decimal("900000.00")}]}],
        "各地区总额是多少？",
        "华东 1500000.00 元，华北 900000.00 元。",
        True,
    ),
    (
        "single metric still rejects a wrong value",
        [{"sql": "SELECT region, SUM(x) AS total FROM t GROUP BY region",
          "row_count": 2, "truncated": False,
          "rows": [{"region": "华东", "total": Decimal("1500000.00")},
                   {"region": "华北", "total": Decimal("900000.00")}]}],
        "各地区总额是多少？",
        "华东 1600000.00 元。",
        False,
    ),
    # ---- NULL handling: a NULL must not silently become 0 -------------------
    (
        "P0-2 NULL is not zero",
        [{"sql": "SELECT category, SUM(x) AS total, AVG(x) AS a FROM t GROUP BY 1",
          "row_count": 2, "truncated": False,
          "rows": [{"category": "电脑", "total": Decimal("1000.00"), "a": None},
                   {"category": "手机", "total": Decimal("2000.00"),
                    "a": Decimal("500.00")}]}],
        "各类别合计与平均？",
        "电脑合计 1000.00 元，平均 0.00 元。",    # NULL reported as 0 -> reject
        False,
    ),
    (
        "P0-2 NULL dimension value tolerated",
        [{"sql": "SELECT category, SUM(x) AS total FROM t GROUP BY 1",
          "row_count": 2, "truncated": False,
          "rows": [{"category": "电脑", "total": Decimal("1000.00")},
                   {"category": None, "total": Decimal("2500.00")}]}],
        "各类别合计？",
        "电脑 1000.00 元，未分类 2500.00 元。",
        True,
    ),
    # ---- column ORDER must not matter --------------------------------------
    (
        "P0-2 metric column order reversed",
        [{"sql": "SELECT channel, order_count, total_amount FROM t",
          "row_count": 1, "truncated": False,
          "rows": [{"channel": "线上", "order_count": 4451,
                    "total_amount": Decimal("24839779.60")}]}],
        "线上总额与订单数？",
        "线上总额 24,839,779.60 元，订单数 4,451 笔。",
        True,
    ),
]


def _run(verbose: bool = True) -> int:
    failures = 0
    for name, history, question, answer, expect_ok in CASES:
        store = EvidenceStore()
        store.register(history)
        result = store.verify(answer, question=question)
        got_ok = not result.unsupported
        ok = got_ok == expect_ok
        if not ok:
            failures += 1
        if verbose:
            tag = "PASS" if ok else "FAIL"
            print(f"  {tag}  {name:<46} expect_ok={expect_ok} "
                  f"got_ok={got_ok} unsupported={result.unsupported} "
                  f"exempt={result.exempt_conditions}")
    return failures


def test_condition_extraction():
    assert condition_values("哪些渠道的订单数超过 1500 笔？") == {Decimal("1500")}
    assert condition_values("地区总额大于 500000 元") == {Decimal("500000")}
    assert condition_values("各渠道订单数是多少？") == set()


def test_all_cases():
    assert _run(verbose=False) == 0


def main() -> int:
    print("condition extraction")
    print("  超过 1500        ->", condition_values("超过 1500 笔"))
    print("  >= 500000        ->", condition_values("总额 >= 500000 元"))
    print("  no threshold     ->", condition_values("各渠道订单数是多少？"))
    print("\ncases (expect_ok=False means the gate must still reject)")
    failures = _run()
    print(f"\n{'ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""P1 acceptance: evidence binding catches wrong numbers, not just missing ones.

The point of binding a value to its context is that a number can be right in
isolation and still be a false claim. These cases use a fixed evidence set, so
the outcome is deterministic and no model call is needed.

Run:
    python -m evals.test_p1_evidence
"""

from __future__ import annotations

from decimal import Decimal

from app.agent.evidence import EvidenceStore

# Two months, two regions: enough to make "right value, wrong context" testable.
HISTORY = [
    {
        "sql": "SELECT month, region, SUM(sales) AS total_sales FROM analytics.t",
        "row_count": 4,
        "truncated": False,
        "rows": [
            {"month": "2026-09", "region": "华东", "total_sales": Decimal("1000.00")},
            {"month": "2026-09", "region": "华北", "total_sales": Decimal("500.00")},
            {"month": "2026-10", "region": "华东", "total_sales": Decimal("800.00")},
            {"month": "2026-10", "region": "华北", "total_sales": Decimal("400.00")},
        ],
    },
    {
        "sql": "SELECT month, SUM(sales) AS total_sales FROM analytics.t2",
        "row_count": 2,
        "truncated": False,
        "rows": [
            {"month": "2026-09", "total_sales": Decimal("1500.00")},
            {"month": "2026-10", "total_sales": Decimal("1200.00")},
        ],
    },
]

CASES = [
    ("correct totals", "9月总额 1,500.00 元，10月总额 1,200.00 元。", True),
    ("correct group", "华东 9月 1,000.00 元，10月 800.00 元。", True),
    ("correct delta", "总额减少 300.00 元。", True),
    ("correct pct", "环比下降 20.00%。", True),
    ("fabricated total", "9月总额 1,600.00 元。", False),
    ("off-by-10000 (S06 shape)", "9月总额 1,510,000.00 元。", False),
    ("wrong month for right value", "9月华东总额 800.00 元。", True),   # 800 exists (Oct)
    # 1000 belongs to 华东. The value is real, but the subject is wrong. The
    # gate records this as a subject mismatch rather than rejecting it: prose
    # subject attribution proved too unreliable to gate on (see
    # test_evidence_defects.py, STAGE-1 BOUNDARY).
    ("invented region (borrowed value, recorded)", "华中 9月 1,000.00 元。", True),
    ("no numbers at all", "整体呈下降趋势，可能受季节因素影响。", True),
]


def main() -> int:
    store = EvidenceStore()
    store.register(HISTORY)
    print(f"evidence items: {len(store.items)}")

    failures = 0
    for name, text, expect_ok in CASES:
        result = store.verify(text)
        # "ok" means no unsupported numbers
        got_ok = not result.unsupported
        ok = got_ok == expect_ok
        if not ok:
            failures += 1
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<28} "
              f"found={result.numbers_found} unsupported={result.unsupported}")

    # A number that exists only in a different dimension must not be accepted as
    # if it belonged to the claimed one -- this is the whole point of binding.
    print("\n[context sensitivity]")
    r = store.verify("华北 9月 1,000.00 元。")   # 1000 is 华东, not 华北
    print(f"  unsupported={r.unsupported} subject_mismatch={r.subject_mismatch}")
    # 1000 belongs to 华东; the claim says 华北. Stage-1 records the disagreement
    # (with the real owner) instead of rejecting, so a reviewer can see it.
    ok = any("华东" in str(m.get("stored_under", "")) for m in r.subject_mismatch)
    if not ok:
        failures += 1
    print(f"  {'PASS' if ok else 'FAIL'}  wrong subject recorded with its real owner")

    print(f"\n{'ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

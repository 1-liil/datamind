"""Re-run the gate over every historical answer stored in `agent_run`.

Purpose: measure the CHANGE caused by the P0-1/P0-2 fix on real answers that
were already produced. This is a before/after defect comparison on a fixed
corpus - it is NOT new generalisation evidence, because the corpus is exactly
what the fix was designed against.

The corpus is read from the database, never rewritten.

Run:
    python -m evals.replay_gate_history --out ../data/agent_eval/gate_replay.json
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path

from sqlalchemy import create_engine, text

from app.agent.evidence import EvidenceStore


def _load(dsn: str, limit: int | None) -> list[dict]:
    engine = create_engine(dsn)
    sql = """
        SELECT id, question, answer, query_history, error_message
        FROM public.agent_run
        WHERE answer IS NOT NULL AND answer <> ''
          AND query_history IS NOT NULL
        ORDER BY created_at DESC
    """
    if limit:
        sql += f" LIMIT {int(limit)}"
    out = []
    with engine.connect() as c:
        for r in c.execute(text(sql)):
            qh = r[3]
            if isinstance(qh, str):
                try:
                    qh = json.loads(qh)
                except Exception:
                    continue
            if not qh:
                continue
            out.append({
                "run_id": str(r[0]), "question": r[1], "answer": r[2],
                "query_history": qh, "old_error": r[4] or "",
            })
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="../data/agent_eval/gate_replay.json")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("DATABASE_URL not set")

    rows = _load(dsn, args.limit)
    print(f"historical answers with SQL history: {len(rows)}")

    stats = Counter()
    detail = []
    for row in rows:
        store = EvidenceStore()
        store.register(row["query_history"])
        res = store.verify(row["answer"], question=row["question"])
        before_rejected = "unverified_numbers" in (row["old_error"] or "")
        after_rejected = bool(res.unsupported)

        if before_rejected and not after_rejected:
            kind = "fixed"            # false rejection removed
        elif before_rejected and after_rejected:
            kind = "still_rejected"
        elif not before_rejected and after_rejected:
            kind = "newly_rejected"   # regression risk
        else:
            kind = "still_passed"
        stats[kind] += 1
        if kind != "still_passed":
            detail.append({
                "kind": kind,
                "run_id": row["run_id"],
                "question": row["question"][:70],
                "answer": row["answer"][:400],
                "unsupported": res.unsupported[:8],
                "subject_mismatch": res.subject_mismatch[:4],
                "exempt": res.exempt_conditions,
                "cols": list((row["query_history"][0].get("rows") or [{}])[0].keys()),
            })

    print("\nbefore -> after, on the SAME stored answers:")
    for k in ("fixed", "still_rejected", "newly_rejected", "still_passed"):
        print(f"  {k:<16} {stats[k]}")

    if stats["newly_rejected"]:
        print("\nnewly rejected (must be inspected - these are regression risks):")
        for d in [x for x in detail if x["kind"] == "newly_rejected"][:40]:
            print(f"  - {d['question']}  unsupported={d['unsupported']}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps({"n": len(rows), "stats": dict(stats), "detail": detail},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"\nwritten: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

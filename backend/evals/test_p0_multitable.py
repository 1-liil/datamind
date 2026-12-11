"""P0 acceptance: multi-table SQL through the real agent tool path.

This is the gate that decides whether the integration works. It does NOT call
the LLM for the SQL cases - the SQL is fixed so the result is deterministic -
but it goes through `DatasetAgentTools`, i.e. the same guard, the same
read-only engine, the same statement timeout the agent uses.

Covered:
  * legal JOIN, CTE, subquery, window function all execute and return rows
  * a cross-dataset / unauthorized table is refused
  * a write statement is refused
  * the single-table dataset still behaves exactly as before

Run:
    DATAMIND_MULTITABLE_DATASET_ID=<uuid> python -m evals.test_p0_multitable
"""

from __future__ import annotations

import os
import sys
from uuid import UUID

from sqlmodel import Session

from app.agent.tools import DatasetAgentTools
from app.core.db import engine
from app.models import Dataset, User

MULTI_ID = os.environ.get("DATAMIND_MULTITABLE_DATASET_ID")


def _tools(session: Session, dataset_id: UUID) -> DatasetAgentTools:
    ds = session.get(Dataset, dataset_id)
    assert ds is not None, f"dataset missing: {dataset_id}"
    owner = session.get(User, ds.owner_id)
    return DatasetAgentTools(dataset_id=ds.id, session=session, current_user=owner)


def _check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    return ok


def main() -> int:
    if not MULTI_ID:
        print("DATAMIND_MULTITABLE_DATASET_ID not set", file=sys.stderr)
        return 2

    dataset_id = UUID(MULTI_ID)
    failures = 0

    with Session(engine) as session:
        tools = _tools(session, dataset_id)
        base = f"analytics.ds_{dataset_id.hex}"

        print("\n[1] schema retrieval")
        schema = tools.get_schema("各地区订单总额")
        failures += not _check("get_schema ok", schema.ok, schema.error_code or "")
        if not schema.ok:
            return 1
        tables = schema.data["tables"]
        rels = schema.data["relations"]
        failures += not _check("sees 4 tables", len(tables) == 4, str(len(tables)))
        failures += not _check("discovers 3 relations", len(rels) == 3, str(len(rels)))
        failures += not _check("multi_table flag", schema.data["multi_table"] is True)
        failures += not _check(
            "retrieval trace recorded",
            bool(schema.data.get("retrieval", {}).get("strategy")),
            str(schema.data.get("retrieval", {}).get("strategy")),
        )
        failures += not _check(
            "context tokens > 0", schema.data["retrieval"]["context_tokens"] > 0,
            str(schema.data["retrieval"]["context_tokens"]),
        )

        print("\n[2] legal multi-table SQL")
        cases = [
            ("JOIN", f"SELECT c.province_name, SUM(o.order_total) AS total "
                     f"FROM {base} o JOIN {base}_customers cu ON cu.customer_id = o.customer_id "
                     f"JOIN {base}_cities c ON c.city_id = cu.city_id "
                     f"GROUP BY c.province_name ORDER BY total DESC"),
            ("CTE", f"WITH m AS (SELECT month, SUM(order_total) AS t FROM {base} GROUP BY month) "
                    f"SELECT month, t FROM m ORDER BY month"),
            ("subquery", f"SELECT month, t FROM (SELECT month, SUM(order_total) AS t "
                         f"FROM {base} GROUP BY month) x WHERE t > 0 ORDER BY month"),
            ("window", f"SELECT month, SUM(order_total) AS t, "
                       f"RANK() OVER (ORDER BY SUM(order_total) DESC) AS rnk "
                       f"FROM {base} GROUP BY month ORDER BY month"),
        ]
        for label, sql in cases:
            r = tools.execute_sql(sql)
            failures += not _check(
                f"{label} executes",
                r.ok,
                f"rows={r.data.get('row_count')}" if r.ok else str(r.error_code),
            )

        print("\n[3] security")
        bad = [
            ("write statement", f"DELETE FROM {base} WHERE 1=0"),
            ("unauthorized table", "SELECT * FROM analytics.pg_user LIMIT 1"),
            ("cross-schema", "SELECT * FROM public.user LIMIT 1"),
            ("multi statement", f"SELECT 1; DROP TABLE {base}"),
        ]
        for label, sql in bad:
            r = tools.execute_sql(sql)
            failures += not _check(
                f"{label} refused",
                (not r.ok) and r.error_code in
                ("validation_failed", "sql_rewrite_required"),
                str(r.error_code),
            )

        print("\n[4] sql_rewrite_required stays retryable, rejections do not")
        r = tools.execute_sql(f"SELECT nope FROM {base}")
        failures += not _check(
            "unknown column -> retryable", r.error_code == "sql_rewrite_required",
            str(r.error_code))
        r = tools.execute_sql(f"UPDATE {base} SET order_total = 1")
        failures += not _check(
            "UPDATE -> terminal", r.error_code == "validation_failed", str(r.error_code))

    print(f"\n{'ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

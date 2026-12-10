"""Load the generated retail dataset into PostgreSQL and verify invariants.

Steps
-----
1. Apply schema.sql (drops + recreates retail.* tables)
2. COPY every tables/<name>.csv.gz into its table
3. Run referential-integrity + accounting checks
4. Write consistency_report.json

Invariants checked
------------------
R1  every declared FK has zero orphan rows
R2  orders.order_total == items_subtotal - discount + shipping + tax
R3  SUM(order_items.line_total) per order == orders.items_subtotal
R4  payments.paid_amount <= orders.order_total
R5  refunds.refund_amount <= orders.order_total
R6  order_items.unit_cost == products.cost_price (at generation time)
R7  no duplicate primary keys
R8  order_status in known enum set
R9  every order_items.order_id exists (fast-path sanity on the big table)

Usage
-----
    python scripts/v11_db/load_and_verify.py --dsn "postgresql://postgres:pw@127.0.0.1:55432/app"
    python scripts/v11_db/load_and_verify.py --data data/v11_retail --verify-only
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from pathlib import Path
from typing import Any

import psycopg


def load(dsn: str, data_dir: Path) -> dict[str, int]:
    schema_sql = (data_dir / "schema.sql").read_text(encoding="utf-8")
    manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    order = list(manifest["detail"].keys())

    counts: dict[str, int] = {}
    t0 = time.perf_counter()
    with psycopg.connect(dsn, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = 0")
            cur.execute("DROP SCHEMA IF EXISTS retail CASCADE")
            conn.commit()
            for stmt in _split_sql(schema_sql):
                cur.execute(stmt)
            conn.commit()

        for name in order:
            path = data_dir / "tables" / f"{name}.csv.gz"
            if not path.exists():
                continue
            cols = manifest["detail"][name]
            header = _header(path)
            t1 = time.perf_counter()
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                with conn.cursor().copy(
                    f"COPY retail.{name} ({', '.join(header)}) "
                    f"FROM STDIN WITH (FORMAT csv, HEADER true)"
                ) as cp:
                    for chunk in iter(lambda: fh.read(1 << 20), ""):
                        cp.write(chunk)
            conn.commit()
            n = cp.rowcount if hasattr(cp, "rowcount") else -1
            counts[name] = n
            print(f"  loaded {name:<30} {n:>9,} rows  "
                  f"({time.perf_counter() - t1:.1f}s)")
    print(f"[ok] load finished in {time.perf_counter() - t0:.1f}s")
    return counts


def _header(path: Path) -> list[str]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return fh.readline().strip().split(",")


def _split_sql(sql: str) -> list[str]:
    """Split on semicolons outside of quoted strings (sufficient for our DDL)."""
    stmts, buf, in_q = [], [], False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            if in_q and i + 1 < len(sql) and sql[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            in_q = not in_q
            buf.append(ch)
        elif ch == ";" and not in_q:
            stmt = _clean("".join(buf))
            if stmt:
                stmts.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = _clean("".join(buf))
    if tail:
        stmts.append(tail)
    return stmts


def _clean(stmt: str) -> str:
    """Drop whole-line `--` comments, then trim."""
    lines = [ln for ln in stmt.splitlines() if not ln.lstrip().startswith("--")]
    return "\n".join(lines).strip()


def verify(dsn: str, data_dir: Path) -> dict[str, Any]:
    manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    out: dict[str, Any] = {"checks": [], "passed": 0, "failed": 0}

    def check(cid: str, desc: str, sql: str, expect_zero: bool = True) -> None:
        t = time.perf_counter()
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("SET statement_timeout = '300s'")
            cur.execute(sql)
            row = cur.fetchone()
        val = row[0] if row else None
        ok = (val == 0) if expect_zero else bool(val)
        out["checks"].append({
            "id": cid, "desc": desc, "value": val, "ok": ok,
            "elapsed_ms": round((time.perf_counter() - t) * 1000, 1),
        })
        out["passed" if ok else "failed"] += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {cid} {desc} -> {val}")

    # R1: referential integrity for every declared FK
    for tname, meta in manifest["detail"].items():
        for fk in meta["fks"]:
            sql = (
                f"SELECT count(*) FROM retail.{tname} c "
                f"LEFT JOIN retail.{fk['table']} p "
                f"ON c.{fk['column']} = p.{fk['ref']} "
                f"WHERE c.{fk['column']} IS NOT NULL AND p.{fk['ref']} IS NULL"
            )
            check(f"R1.{tname}.{fk['column']}", f"no orphan FK to {fk['table']}", sql)

    # R2 / R3 / R4 / R5 accounting
    check("R2.order_total", "order_total == subtotal - discount + ship + tax",
          "SELECT count(*) FROM retail.orders WHERE round(order_total,2) <> "
          "round(items_subtotal - discount_amount + shipping_fee + tax_amount, 2)")
    check("R3.items_subtotal", "sum(line_total) == orders.items_subtotal",
          "SELECT count(*) FROM ("
          "  SELECT o.order_id, round(o.items_subtotal,2) a, round(coalesce(sum(i.line_total),0),2) b"
          "  FROM retail.orders o LEFT JOIN retail.order_items i USING (order_id)"
          "  GROUP BY o.order_id, o.items_subtotal HAVING round(o.items_subtotal,2) <> round(coalesce(sum(i.line_total),0),2)"
          ") t")
    check("R4.payments_le_total", "payments.paid_amount <= order_total",
          "SELECT count(*) FROM retail.payments p JOIN retail.orders o USING (order_id) "
          "WHERE p.paid_amount > o.order_total + 0.01")
    check("R5.refunds_le_total", "refunds.refund_amount <= order_total",
          "SELECT count(*) FROM retail.refunds r JOIN retail.orders o USING (order_id) "
          "WHERE r.refund_amount > o.order_total + 0.01")

    # R6 unit cost consistency
    check("R6.unit_cost", "order_items.unit_cost == products.cost_price",
          "SELECT count(*) FROM retail.order_items i JOIN retail.products p USING (product_id) "
          "WHERE i.unit_cost <> p.cost_price")

    # R7 duplicate PKs (spot-check the small dims + the two biggest facts)
    for t in ("products", "customers", "orders", "order_items"):
        pk = manifest["detail"][t]["pk"]
        check(f"R7.{t}", f"no duplicate {pk}",
              f"SELECT count(*) - count(DISTINCT {pk}) FROM retail.{t}")

    # R8 enum validity
    check("R8.order_status", "orders.status within known enum",
          "SELECT count(*) FROM retail.orders WHERE status NOT IN "
          "('pending','paid','shipped','delivered','completed','cancelled','returned','refunded')")

    # R9 big-table orphan check via anti-join
    check("R9.order_items_order", "every order_items.order_id exists",
          "SELECT count(*) FROM retail.order_items i "
          "WHERE NOT EXISTS (SELECT 1 FROM retail.orders o WHERE o.order_id = i.order_id)")

    # R10: the accounting identities above are NULL-tolerant (NULL = NULL),
    # so they pass vacuously if a money column is entirely NULL. Assert real
    # coverage: every monetary column must be non-null on >=99% of rows.
    money_cols = [
        ("orders", "items_subtotal"), ("orders", "order_total"),
        ("orders", "discount_amount"), ("order_items", "line_total"),
        ("order_items", "unit_price"), ("order_items", "unit_cost"),
        ("payments", "paid_amount"), ("refunds", "refund_amount"),
        ("products", "list_price"), ("products", "cost_price"),
    ]
    for tbl, colname in money_cols:
        check(f"R10.{tbl}.{colname}", f"{colname} non-null coverage >= 99.5%",
              f"SELECT CASE WHEN count(*) = 0 THEN 1 ELSE "
              f"CASE WHEN count({colname})::numeric / count(*) < 0.995 THEN 1 ELSE 0 END END "
              f"FROM retail.{tbl}")
    check("R10.orders.positive_total", "order_total has positive values",
          "SELECT CASE WHEN count(*) FILTER (WHERE order_total > 0) = 0 THEN 1 ELSE 0 END "
          "FROM retail.orders")

    out["tables"] = manifest["tables"]
    out["columns"] = manifest["columns"]
    out["total_rows"] = manifest["total_rows"]
    out["rows_scale"] = manifest["rows_scale"]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--data", default="data/v11_retail")
    ap.add_argument("--skip-load", action="store_true")
    ap.add_argument("--report", default="")
    args = ap.parse_args()
    data_dir = Path(args.data)

    if not args.skip_load:
        load(args.dsn, data_dir)
    report = verify(args.dsn, data_dir)
    target = Path(args.report) if args.report else data_dir / "consistency_report.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] {report['passed']} passed / {report['failed']} failed -> {target}")
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

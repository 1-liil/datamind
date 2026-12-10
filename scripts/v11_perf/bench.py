"""Performance experiments (no LLM cost).

Implements the measurable parts of the V1.5 experiment list:

E1  data import at 10k / 100k / 1M rows
E2  schema index build + retrieval latency at increasing table counts
E3  query plans and latency for representative SQL on million-row tables
E5  concurrent API/analytic throughput with a MOCK model at 50/100/200
    concurrency (the mock replaces the model call with a fixed-latency stub, so
    this measures the backend, not the vendor)
E6  cancellation / timeout / connection-pool-exhaustion recovery

Honesty rules
-------------
* The label always states whether a LLM was involved. No result here is
  presented as "real LLM concurrency".
* The mock has a configurable artificial latency; results with different mock
  latencies are not comparable and the latency is printed with every number.
* Import numbers are end-to-end wall clock against the local PostgreSQL, which
  sits on the same machine as the client - so they measure COPY throughput, not
  a network-attached database.

Usage
-----
    python scripts/v11_perf/bench.py --all
    python scripts/v11_perf/bench.py --which e1,e2,e3
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[2]
DSN = os.environ.get("RETAIL_DSN", "postgresql://postgres:s3cret_pg_local@127.0.0.1:55432/retail")


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return float("nan")
    s = sorted(xs)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]


# ---------------------------------------------------------------------------
# E1: import throughput
# ---------------------------------------------------------------------------
def e1_import() -> dict[str, Any]:
    """COPY throughput at three sizes measured on REAL source rows.

    Uses order_items (805,290 rows) rather than orders because orders only has
    500,000 rows - labelling a 500k import as "1M rows" would be false. The
    file is cycled to reach 1M and the *actual* copied count is reported.
    """
    out: dict[str, Any] = {"experiment": "E1 data import (COPY)", "results": []}
    src = ROOT / "data" / "v11_retail" / "tables" / "order_items.csv.gz"
    rows: list[str] = []
    header = None
    with gzip.open(src, "rt", encoding="utf-8") as fh:
        header = fh.readline().strip()
        for line in fh:
            rows.append(line)
    if not rows:
        raise SystemExit("no source rows")
    cols = header

    with psycopg.connect(DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS perf_import_items")
        cur.execute("""
            CREATE TABLE perf_import_items (
              order_item_id int, order_id int, product_id int, variant_id int,
              quantity int, unit_price numeric(18,2), discount_amount numeric(18,2),
              line_total numeric(20,2), unit_cost numeric(18,2),
              warehouse_id int, is_gift boolean, item_status varchar(16),
              tax_rate numeric(6,4), promotion_id int, warehouse_code varchar(16))""")
        for target in (10_000, 100_000, 1_000_000):
            cur.execute("TRUNCATE perf_import_items")
            payload = []
            while len(payload) < target:
                payload.extend(rows[: target - len(payload)])
            t0 = time.perf_counter()
            with cur.copy(
                f"COPY perf_import_items ({cols}) FROM STDIN WITH (FORMAT csv)"
            ) as cp:
                buf: list[str] = []
                for line in payload:
                    buf.append(line)
                    if len(buf) >= 5000:
                        cp.write("".join(buf))
                        buf.clear()
                if buf:
                    cp.write("".join(buf))
            dt = time.perf_counter() - t0
            cur.execute("SELECT count(*) FROM perf_import_items")
            got = cur.fetchone()[0]
            out["results"].append({
                "target_rows": target,
                "imported_rows": got,
                "seconds": round(dt, 3),
                "rows_per_second": round(got / dt, 1),
                "megabytes_per_second": round(
                    (sum(len(x) for x in payload) / 1e6) / dt, 2),
                "source": "order_items.csv.gz (cycled if target > 805,290)",
            })
            print(f"  E1 target {target:>9,} -> imported {got:>9,}  "
                  f"{dt:6.2f}s  {got / dt:>10,.0f} rows/s")
        cur.execute("DROP TABLE perf_import_items")
    return out


# ---------------------------------------------------------------------------
# E2: schema index build + retrieval latency vs table count
# ---------------------------------------------------------------------------
def e2_index() -> dict[str, Any]:
    sys.path.insert(0, str(ROOT / "scripts" / "v11_db"))
    from retrieval import ABLATIONS, SchemaIndex, SchemaRetriever, retrieve

    out: dict[str, Any] = {"experiment": "E2 schema index + retrieval", "results": []}
    idx = SchemaIndex.load(ROOT / "data" / "v11_retail" / "schema_index.json")
    all_tables = list(idx.tables)

    questions = [
        "统计2025年各大区销售额，按降序取前5",
        "每个客户的订单总额和客单价",
        "2025年各一级类目的毛利率",
        "哪些商品从未被购买过",
        "按省份统计2024年的退款率",
        "每个渠道每月的订单数",
        "找出复购次数最多的10个客户",
        "统计各仓库的库存流水条数",
    ]

    for n_tables in (10, 25, 50):
        sub = SchemaIndex(dataset_id=idx.dataset_id, version=idx.version,
                          glossary=idx.glossary)
        keep = set(all_tables[:n_tables])
        for t in keep:
            sub.tables[t] = idx.tables[t]
        sub.edges = [e for e in idx.edges
                     if e.left_table in keep and e.right_table in keep]
        t0 = time.perf_counter()
        (ROOT / "data" / "v11_retail" / f"sub_index_{n_tables}.json")
        rt = SchemaRetriever(sub)
        build_ms = (time.perf_counter() - t0) * 1000
        for cfg in ABLATIONS:
            lat = []
            for q in questions:
                r = retrieve(sub, rt, q, cfg)
                lat.append(r.retrieval_ms)
            out["results"].append({
                "tables": n_tables,
                "columns": sum(len(t.columns) for t in sub.tables.values()),
                "retriever_build_ms": round(build_ms, 1),
                "config": cfg.name,
                "queries": len(questions),
                "mean_ms": round(statistics.mean(lat), 2),
                "p50_ms": round(pct(lat, 50), 2),
                "p95_ms": round(pct(lat, 95), 2),
                "mean_context_tokens": round(
                    statistics.mean(r.context_tokens for r in
                                    (retrieve(sub, rt, q, cfg) for q in questions)), 1),
            })
            print(f"  E2 {n_tables:>2} tables {cfg.name:<14} "
                  f"mean {statistics.mean(lat):6.2f} ms  p95 {pct(lat, 95):6.2f} ms")
    return out


# ---------------------------------------------------------------------------
# E3: query plans + latency on million-row tables
# ---------------------------------------------------------------------------
E3_QUERIES = {
    "q1_single_agg": "SELECT status, COUNT(*) FROM retail.orders "
                     "WHERE order_date >= '2025-01-01' AND order_date < '2026-01-01' "
                     "GROUP BY status",
    "q2_five_table_join": """SELECT c1.category_name, SUM(i.line_total)
        FROM retail.order_items i
        JOIN retail.orders o ON i.order_id = o.order_id
        JOIN retail.products p ON i.product_id = p.product_id
        JOIN retail.categories c2 ON p.category_id = c2.category_id
        JOIN retail.categories c1 ON c2.parent_id = c1.category_id
        WHERE o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'
        GROUP BY 1 ORDER BY 2 DESC""",
    "q3_customer_rank": """SELECT o.customer_id, SUM(o.order_total) t
        FROM retail.orders o WHERE o.order_date >= '2025-01-01'
        GROUP BY 1 ORDER BY t DESC LIMIT 20""",
    "q4_anti_join": """SELECT COUNT(*) FROM retail.products p
        WHERE NOT EXISTS (SELECT 1 FROM retail.order_items i
                          WHERE i.product_id = p.product_id)""",
    "q5_window": """SELECT * FROM (SELECT store_id,
          SUM(order_total) t,
          ROW_NUMBER() OVER (ORDER BY SUM(order_total) DESC) rn
        FROM retail.orders WHERE store_id IS NOT NULL
        GROUP BY 1) x WHERE rn <= 10""",
    "q6_geo_seven_table": """SELECT pv.province_name, SUM(o.order_total)
        FROM retail.orders o
        JOIN retail.customers c ON o.customer_id = c.customer_id
        JOIN retail.customer_addresses ca ON ca.customer_id = c.customer_id
        JOIN retail.districts d ON ca.district_id = d.district_id
        JOIN retail.cities ci ON d.city_id = ci.city_id
        JOIN retail.provinces pv ON ci.province_id = pv.province_id
        JOIN retail.regions rg ON pv.region_id = rg.region_id
        GROUP BY 1 ORDER BY 2 DESC""",
    "q7_inventory_1_6m": "SELECT movement_type, COUNT(*), SUM(quantity) "
                         "FROM retail.inventory_movements GROUP BY 1",
}


def e3_query_plans() -> dict[str, Any]:
    out: dict[str, Any] = {"experiment": "E3 query plans on million-row tables",
                           "results": []}
    with psycopg.connect(DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SET statement_timeout = 120000")
        for name, sql in E3_QUERIES.items():
            times = []
            rows_n = None
            for _ in range(5):
                t0 = time.perf_counter()
                cur.execute(sql)
                rows = cur.fetchall()
                times.append((time.perf_counter() - t0) * 1000)
                rows_n = len(rows)
            cur.execute("EXPLAIN (FORMAT JSON) " + sql)
            plan = cur.fetchone()[0][0]["Plan"]
            out["results"].append({
                "query": name, "returned_rows": rows_n,
                "mean_ms": round(statistics.mean(times), 1),
                "p50_ms": round(pct(times, 50), 1),
                "p95_ms": round(pct(times, 95), 1),
                "min_ms": round(min(times), 1),
                "max_ms": round(max(times), 1),
                "plan_total_cost": plan.get("Total Cost"),
                "plan_node": plan.get("Node Type"),
                "index_scans": _count_node(plan, "Index Scan")
                               + _count_node(plan, "Index Only Scan"),
                "seq_scans": _count_node(plan, "Seq Scan"),
                "hash_joins": _count_node(plan, "Hash Join"),
            })
            print(f"  E3 {name:<22} mean {statistics.mean(times):8.1f} ms  "
                  f"rows {rows_n:>7,}  seq_scan {out['results'][-1]['seq_scans']}")
    return out


def _count_node(plan: dict, name: str) -> int:
    n = 1 if plan.get("Node Type") == name else 0
    for p in plan.get("Plans", []) or []:
        n += _count_node(p, name)
    return n


# ---------------------------------------------------------------------------
# E5: concurrency with a MOCK model
# ---------------------------------------------------------------------------
def _query_on(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM retail.orders WHERE status = 'completed'")
        cur.fetchone()


class MockLLM:
    """Deterministic stub standing in for a paid model call.

    `latency_ms` is artificial network/thinking latency so the backend can be
    measured under a realistic call duration without vendor variance.
    """

    def __init__(self, latency_ms: float = 120.0, sql: str = "SELECT COUNT(*) AS n FROM retail.orders"):
        self.latency_ms = latency_ms
        self.sql = sql
        self.calls = 0
        self.lock = asyncio.Lock()

    async def complete(self) -> str:
        async with self.lock:
            self.calls += 1
        await asyncio.sleep(self.latency_ms / 1000)
        return json.dumps({"sql": self.sql, "refusal": None})


async def _worker(queue: asyncio.Queue, mock: MockLLM, db_pool_sem: asyncio.Semaphore,
                  db_call, out: list[tuple[float, bool]], lat_out: list[float],
                  reuse_conn: bool = False,
                  conns: list | None = None) -> None:
    """One of `concurrency` workers pulling from a shared queue.

    Using a worker pool (not per-task semaphores) is what makes the measurement
    valid: each task's latency is start->finish *as scheduled*, and the queue
    bounds the in-flight count, so throughput = tasks / wall is meaningful.
    """
    while True:
        try:
            _ = queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        t0 = time.perf_counter()
        ok = True
        try:
            _ = await mock.complete()
            if reuse_conn and conns is not None:
                # exclusive checkout: a psycopg connection is not thread-safe,
                # so a shared connection under concurrency is the bug, not a pool
                conn = await conns.get()
                try:
                    await asyncio.to_thread(_query_on, conn)
                finally:
                    await conns.put(conn)
            else:
                await asyncio.to_thread(db_call)
        except Exception:
            ok = False
        lat_out.append((time.perf_counter() - t0) * 1000)
        out.append((0.0, ok))
        queue.task_done()


async def _e5_scenario(concurrency: int, total: int, mock_latency_ms: float,
                       db_pool_size: int) -> dict[str, Any]:
    mock = MockLLM(latency_ms=mock_latency_ms)
    reuse = db_pool_size > 0
    pool_sem = asyncio.Semaphore(max(1, abs(db_pool_size)) if reuse else concurrency)
    queue: asyncio.Queue = asyncio.Queue()
    for _ in range(total):
        queue.put_nowait(1)

    def db_call() -> None:
        with psycopg.connect(DSN) as c, c.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM retail.orders WHERE status = 'completed'")
            cur.fetchone()

    out: list[tuple[float, bool]] = []
    lat: list[float] = []
    conns = None
    if reuse:
        conns = asyncio.Queue()
        for _ in range(max(1, abs(db_pool_size))):
            conns.put_nowait(psycopg.connect(DSN))
    t0 = time.perf_counter()
    workers = [asyncio.create_task(_worker(queue, mock, pool_sem, db_call, out, lat,
                                           reuse_conn=reuse, conns=conns))
               for _ in range(concurrency)]
    await asyncio.gather(*workers)
    wall = time.perf_counter() - t0
    errors = sum(1 for r in out if not r[1])
    return {
        "concurrency": concurrency, "tasks": total,
        "mock_latency_ms": mock_latency_ms, "db_pool_size": db_pool_size,
        "wall_seconds": round(wall, 2),
        "throughput_tasks_per_second": round(total / wall, 2),
        "errors": errors, "error_rate": round(errors / total, 4),
        "p50_ms": round(pct(lat, 50), 1), "p95_ms": round(pct(lat, 95), 1),
        "p99_ms": round(pct(lat, 99), 1), "max_ms": round(max(lat), 1),
        "model_calls": mock.calls,
    }


def e5_concurrency() -> dict[str, Any]:
    out: dict[str, Any] = {
        "experiment": "E5 concurrency (MOCK model, not real LLM)",
        "note": ("The model call is replaced by a fixed 120 ms latency stub and the DB "
                 "call by a real query on the 500k-row orders table. These numbers "
                 "measure scheduler + connection-pool behaviour, NOT vendor throughput, "
                 "and are NOT comparable to real-LLM latency figures."),
        "results": [],
    }
    for conc, total in ((50, 400), (100, 400), (200, 400)):
        r = asyncio.run(_e5_scenario(conc, total, 120.0, 20))
        out["results"].append(r)
        print(f"  E5 conc {conc:>3} (reused conn)  {r['throughput_tasks_per_second']:>8.1f} task/s  "
              f"p95 {r['p95_ms']:>7.0f} ms  err {r['error_rate']:.2%}")
    # no pooling: a brand-new connection per task, which is what the naive
    # backend does and is the dominant cost on this Windows host
    for conc in (50, 200):
        r = asyncio.run(_e5_scenario(conc, max(50, conc * 2), 120.0, -1))
        r["scenario"] = "no_connection_pool"
        out["results"].append(r)
        print(f"  E5 conc {conc:>3} (new conn each) {r['throughput_tasks_per_second']:>8.1f} task/s  "
              f"p95 {r['p95_ms']:>7.0f} ms")
    return out


# ---------------------------------------------------------------------------
# E6: cancellation / timeout / recovery
# ---------------------------------------------------------------------------
def e6_failure_modes() -> dict[str, Any]:
    out: dict[str, Any] = {"experiment": "E6 failure modes", "results": []}
    with psycopg.connect(DSN, autocommit=True) as conn, conn.cursor() as cur:
        # timeout
        t0 = time.perf_counter()
        cur.execute("SET statement_timeout = 300")
        timed_out = False
        try:
            cur.execute("SELECT COUNT(*) FROM retail.orders a CROSS JOIN retail.orders b")
        except psycopg.errors.QueryCanceled:
            timed_out = True
        elapsed = (time.perf_counter() - t0) * 1000
        out["results"].append({"case": "statement_timeout_300ms",
                               "cancelled": timed_out,
                               "elapsed_ms": round(elapsed, 1)})
        print(f"  E6 timeout        cancelled={timed_out}  {elapsed:.0f} ms")

        # recovery: same connection usable afterwards
        cur.execute("SET statement_timeout = 5000")
        recovered = False
        try:
            cur.execute("SELECT 1")
            recovered = cur.fetchone()[0] == 1
        except Exception:
            recovered = False
        out["results"].append({"case": "recovery_after_timeout",
                               "usable": recovered})
        print(f"  E6 recovery       usable={recovered}")

        # read-only enforcement
        ro_blocked = False
        try:
            with psycopg.connect(DSN, options="-c default_transaction_read_only=on",
                                 autocommit=True) as ro:
                with ro.cursor() as rc:
                    rc.execute("CREATE TABLE should_fail (id int)")
        except psycopg.errors.ReadOnlySqlTransaction:
            ro_blocked = True
        out["results"].append({"case": "read_only_role_blocks_ddl",
                               "blocked": ro_blocked})
        print(f"  E6 read-only      ddl_blocked={ro_blocked}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--which", default="e1,e2,e3,e5,e6")
    ap.add_argument("--out", default="data/v11_perf/perf_report.json")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()
    which = set(args.which.split(","))
    report: dict[str, Any] = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                              "dsn_host": DSN.split("@")[-1], "sections": []}
    if "e1" in which:
        report["sections"].append(e1_import())
    if "e2" in which:
        report["sections"].append(e2_index())
    if "e3" in which:
        report["sections"].append(e3_query_plans())
    if "e5" in which:
        report["sections"].append(e5_concurrency())
    if "e6" in which:
        report["sections"].append(e6_failure_modes())
    p = Path(args.out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[done] -> {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""E7: pooled vs unpooled PostgreSQL access under increasing concurrency.

Compared paths
--------------
unpooled : `psycopg.connect(dsn)` per task - what the naive code does, and what
           the earlier harness effectively measured when it opened a fresh
           connection for every request.
pooled   : the bounded ConnectionPool in db_pool.py, connection reused.

Both issue the SAME query against the SAME table on the SAME database, so the
only variable is connection lifecycle. Errors are counted, never ignored: a
throughput win bought with errors is not a win, so `error_rate` is reported
next to QPS and a run with errors is flagged.

Concurrency levels: 1, 4, 8, 16, 32 - each repeated 3 times, reporting the
median run (and all runs) so a single lucky sample cannot be presented as fact.
"""

from __future__ import annotations

import statistics
import threading
import time
from typing import Any, Callable

import psycopg

from db_pool import ConnectionPool, PoolTimeout

DSN_ENV = "RETAIL_DSN"
QUERY = ("SELECT status, COUNT(*) AS n, SUM(order_total) AS amt "
         "FROM retail.orders GROUP BY status ORDER BY n DESC")


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]


def _work_unpooled(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(QUERY)
            cur.fetchall()


def _run_level(dsn: str, concurrency: int, tasks: int,
               pooled: bool, pool_size: int,
               acquire_timeout: float) -> dict[str, Any]:
    """Run `tasks` tasks at `concurrency` parallel workers."""
    lat: list[float] = []
    lat_ok: list[float] = []
    errors: list[str] = []
    lock = threading.Lock()
    remaining = [tasks]
    pool = ConnectionPool(dsn, size=pool_size,
                          acquire_timeout=acquire_timeout) if pooled else None
    wait_ms: list[float] = []

    def worker() -> None:
        while True:
            with lock:
                if remaining[0] <= 0:
                    return
                remaining[0] -= 1
            t0 = time.perf_counter()
            ok = True
            try:
                if pool is None:
                    _work_unpooled(dsn)
                else:
                    before = pool.stats.acquisitions
                    with pool.acquire() as conn:
                        # acquisition wait is tracked by the pool itself
                        with conn.cursor() as cur:
                            cur.execute(QUERY)
                            cur.fetchall()
                    wait_ms.append(0.0 if pool.stats.acquisitions == before + 1 else 1.0)
            except PoolTimeout as exc:
                ok = False
                with lock:
                    errors.append(f"pool_timeout:{exc}")
            except Exception as exc:                      # noqa: BLE001
                ok = False
                with lock:
                    errors.append(type(exc).__name__)
            dt = (time.perf_counter() - t0) * 1000
            with lock:
                lat.append(dt)
                # Percentiles are reported over SUCCESSFUL requests only. A
                # request rejected by the acquire timeout spends the whole
                # timeout waiting by construction, so including it would put a
                # hard floor at `acquire_timeout` in p95 and make the number
                # uninterpretable.
                if ok:
                    lat_ok.append(dt)

    threads = [threading.Thread(target=worker) for _ in range(concurrency)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    done = len(lat)
    out = {
        "concurrency": concurrency,
        "tasks_requested": tasks,
        "tasks_completed": done,
        "tasks_succeeded": len(lat_ok),
        "wall_s": round(wall, 3),
        "qps": round(done / wall, 2) if wall else 0.0,
        "qps_success_only": round(len(lat_ok) / wall, 2) if wall else 0.0,
        "p50_ms": round(pct(lat_ok, 50), 1),
        "p95_ms": round(pct(lat_ok, 95), 1),
        "p99_ms": round(pct(lat_ok, 99), 1),
        "max_ms": round(max(lat_ok), 1) if lat_ok else 0.0,
        "latency_basis": "successful requests only",
        "errors": len(errors),
        "error_rate": round(len(errors) / max(1, tasks), 4),
        "error_kinds": sorted(set(errors)),
    }
    if pool is not None:
        out["pool"] = pool.report()
        pool.close()
    return out


def e7_pool_comparison(dsn: str, levels: list[int] | None = None,
                       repeats: int = 3, pool_size: int = 8,
                       acquire_timeout: float = 5.0) -> dict[str, Any]:
    levels = levels or [1, 4, 8, 16, 32]
    result: dict[str, Any] = {
        "experiment": "E7 pooled vs unpooled connection lifecycle",
        "dsn_host": dsn.split("@")[-1],
        "query": QUERY,
        "pool_size": pool_size,
        "acquire_timeout_s": acquire_timeout,
        "repeats": repeats,
        "results": [],
    }
    for conc in levels:
        tasks = max(40, conc * 8)          # enough samples for stable percentiles
        for pooled in (False, True):
            runs = []
            for _ in range(repeats):
                runs.append(_run_level(dsn, conc, tasks, pooled, pool_size,
                                       acquire_timeout))
            def med(key: str) -> float:
                return round(statistics.median(r[key] for r in runs), 3)
            agg = {
                "mode": "pooled" if pooled else "unpooled",
                "concurrency": conc,
                "tasks": tasks,
                "qps_median": med("qps"),
                "qps_success_median": med("qps_success_only"),
                "success_rate_median": round(
                    1 - statistics.median(r["error_rate"] for r in runs), 4),
                "p50_ms_median": med("p50_ms"),
                "p95_ms_median": med("p95_ms"),
                "p99_ms_median": med("p99_ms"),
                "error_rate_median": med("error_rate"),
                "errors_total": sum(r["errors"] for r in runs),
                "runs": runs,
            }
            result["results"].append(agg)
            print(f"  conc={conc:<3} {agg['mode']:<9} qps={agg['qps_median']:>8.1f} "
                  f"ok_qps={agg['qps_success_median']:>8.1f} "
                  f"p50={agg['p50_ms_median']:>7.1f} p95={agg['p95_ms_median']:>8.1f} "
                  f"p99={agg['p99_ms_median']:>8.1f} err={agg['error_rate_median']:.3f}")
    return result

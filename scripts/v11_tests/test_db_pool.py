"""Regression tests for the bounded connection pool (V1.2 task two).

These encode the eight invariants the brief requires, so a future refactor that
reintroduces shared connections fails loudly instead of silently corrupting
results.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

import sys
from pathlib import Path

PROJ = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJ / "scripts" / "v11_perf"))

from db_pool import ConnectionPool, PoolClosed, PoolTimeout, pool_config_from_env  # noqa: E402


@pytest.fixture(scope="module")
def dsn() -> str:
    d = os.environ.get("RETAIL_DSN")
    if not d:
        pytest.skip("RETAIL_DSN not set")
    import psycopg

    try:
        with psycopg.connect(d, connect_timeout=5) as c:
            c.execute("SELECT 1")
    except Exception:
        pytest.skip("retail database not reachable")
    return d


class TestExclusiveCheckout:

    def test_never_more_than_size_concurrent(self, dsn):
        """Each connection is owned by exactly one caller at a time."""
        pool = ConnectionPool(dsn, size=4, acquire_timeout=5)
        live = [0]
        peak = [0]
        lock = threading.Lock()
        errors: list[str] = []

        def task() -> None:
            try:
                with pool.acquire() as conn:
                    with lock:
                        live[0] += 1
                        peak[0] = max(peak[0], live[0])
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_backend_pid()")
                        assert cur.fetchone()[0] > 0
                    time.sleep(0.01)
                    with lock:
                        live[0] -= 1
            except Exception as exc:                       # noqa: BLE001
                errors.append(repr(exc)[:80])

        threads = [threading.Thread(target=task) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        pool.close()
        assert peak[0] <= 4, f"pool over-checked-out: {peak[0]} > 4"
        assert not errors, errors[:3]
        assert pool.stats.leases_leaked == 0

    def test_distinct_backends_under_concurrency(self, dsn):
        """Concurrent callers must land on different server backends."""
        pool = ConnectionPool(dsn, size=3, acquire_timeout=5)
        pids: set[int] = set()
        lock = threading.Lock()

        def task() -> None:
            with pool.acquire() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid()")
                    with lock:
                        pids.add(cur.fetchone()[0])
                time.sleep(0.02)

        threads = [threading.Thread(target=task) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        pool.close()
        assert 1 < len(pids) <= 3, pids


class TestErrorHandling:

    def test_raised_exception_rolls_back_and_returns(self, dsn):
        pool = ConnectionPool(dsn, size=2, acquire_timeout=5)
        before = pool.stats.rollbacks
        with pytest.raises(ValueError):
            with pool.acquire():
                raise ValueError("boom")
        assert pool.stats.rollbacks == before + 1
        # the slot is reusable immediately
        with pool.acquire() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                assert cur.fetchone()[0] == 1
        pool.close()

    def test_swallowed_sql_error_still_rolls_back(self, dsn):
        """A caller that catches its own SQL error must not poison the pool.

        This is the bug the first implementation had: the generator resumed
        normally (no exception propagated), so nothing triggered a rollback and
        the next borrower inherited an aborted transaction.
        """
        pool = ConnectionPool(dsn, size=1, acquire_timeout=5)
        before = pool.stats.rollbacks
        with pool.acquire() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1/0")
            except Exception:                              # noqa: BLE001
                pass
        assert pool.stats.rollbacks == before + 1, "aborted tx not rolled back"
        with pool.acquire() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM retail.regions")
                assert cur.fetchone()[0] == 7
        pool.close()

    def test_acquire_timeout_is_bounded(self, dsn):
        pool = ConnectionPool(dsn, size=1, acquire_timeout=0.25)
        holder = pool.acquire()
        holder.__enter__()
        t0 = time.perf_counter()
        try:
            with pool.acquire():
                pytest.fail("should not have obtained a second connection")
        except PoolTimeout:
            elapsed = time.perf_counter() - t0
        finally:
            holder.__exit__(None, None, None)
            pool.close()
        assert 0.2 <= elapsed < 2.0, elapsed
        assert pool.stats.timeouts == 1


class TestLifecycle:

    def test_close_is_idempotent_and_rejects_new_acquires(self, dsn):
        pool = ConnectionPool(dsn, size=2)
        pool.close()
        pool.close()                       # must not raise
        with pytest.raises(PoolClosed):
            with pool.acquire():
                pass

    def test_size_must_be_bounded(self, dsn):
        with pytest.raises(ValueError):
            ConnectionPool(dsn, size=0)

    def test_rejects_unbounded_pool(self, dsn):
        """A 0/negative size would be an unbounded pool; refuse it."""
        for bad in (0, -1):
            with pytest.raises(ValueError):
                ConnectionPool(dsn, size=bad)


class TestEnvConfig:

    def test_env_overrides_take_effect(self, monkeypatch):
        monkeypatch.setenv("DATAMIND_POOL_SIZE", "6")
        monkeypatch.setenv("DATAMIND_POOL_TIMEOUT_S", "2.5")
        cfg = pool_config_from_env()
        assert cfg["size"] == 6
        assert cfg["acquire_timeout"] == 2.5

    def test_absurd_pool_size_rejected(self, monkeypatch):
        """Guard against 'fix saturation by adding connections'."""
        monkeypatch.setenv("DATAMIND_POOL_SIZE", "9999")
        with pytest.raises(ValueError):
            pool_config_from_env()

    def test_defaults_when_unset(self, monkeypatch):
        monkeypatch.delenv("DATAMIND_POOL_SIZE", raising=False)
        monkeypatch.delenv("DATAMIND_POOL_TIMEOUT_S", raising=False)
        cfg = pool_config_from_env(default_size=8)
        assert cfg["size"] == 8
        assert cfg["acquire_timeout"] == 5.0

"""A bounded, thread-safe PostgreSQL connection pool.

Why this module exists
----------------------
The earlier performance harness shared ONE `psycopg.Connection` across many
threads. A psycopg connection is **not thread-safe**: two threads issuing
queries on the same connection interleave their protocol frames on one socket,
which produces either a hard failure or - far worse - results returned to the
wrong caller. That is exactly the "large error rate under concurrency" that was
observed and attributed to "pooling being unstable".

The fix is not "more connections". It is:
  * one connection checked out exclusively by one caller at a time
  * guaranteed return on success AND on exception
  * rollback when a transaction is aborted, so the connection is not handed
    back dirty
  * bounded waiting with an explicit acquisition timeout
  * graceful shutdown that closes every connection once

Design choice: a single mechanism. This is a hand-rolled pool over psycopg
because the evaluation harness needs per-acquisition timing (queue wait,
timeout counts) that `psycopg_pool` does not expose in the same shape, and
because the application layer already uses SQLAlchemy's own QueuePool - adding
`psycopg_pool` on top would mean three pools for two databases. Exactly one pool
per concern is the rule here.
"""

from __future__ import annotations

import queue
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

import psycopg


class PoolTimeout(RuntimeError):
    """Raised when a connection cannot be acquired within `acquire_timeout`."""


class PoolClosed(RuntimeError):
    """Raised when acquiring from a pool that has been shut down."""


# ---------------------------------------------------------------------------
# Per-process accounting
# ---------------------------------------------------------------------------
@dataclass
class PoolStats:
    acquisitions: int = 0
    waits: int = 0                 # acquisitions that had to block at all
    timeouts: int = 0              # acquisitions that raised PoolTimeout
    wait_ms_total: float = 0.0
    max_wait_ms: float = 0.0
    rollbacks: int = 0
    leases_returned: int = 0
    leases_leaked: int = 0         # checked out but never returned

    def record_wait(self, ms: float) -> None:
        if ms > 0.05:
            self.waits += 1
        self.wait_ms_total += ms
        self.max_wait_ms = max(self.max_wait_ms, ms)

    def as_dict(self) -> dict[str, Any]:
        return {
            "acquisitions": self.acquisitions,
            "waits": self.waits,
            "timeouts": self.timeouts,
            "wait_ms_mean": round(self.wait_ms_total / max(1, self.acquisitions), 3),
            "wait_ms_max": round(self.max_wait_ms, 3),
            "rollbacks": self.rollbacks,
            "leases_returned": self.leases_returned,
            "leases_leaked": self.leases_leaked,
        }


# ---------------------------------------------------------------------------
# The pool
# ---------------------------------------------------------------------------
class ConnectionPool:
    """Bounded pool of psycopg connections with exclusive checkout.

    Invariants enforced here:
      1. a connection is owned by exactly one caller at a time (queue handoff)
      2. a failed transaction is rolled back before the connection is reused
      3. a broken connection is discarded, never returned to the pool
      4. shutdown is idempotent and closes everything exactly once
    """

    def __init__(self, dsn: str, size: int = 8, acquire_timeout: float = 5.0,
                 max_idle: int | None = None, connect_options: str | None = None,
                 prewarm: bool = True) -> None:
        if size < 1:
            raise ValueError("pool size must be >= 1; unbounded pools hide DB limits")
        self.dsn = dsn
        self.size = size
        self.acquire_timeout = acquire_timeout
        self.connect_options = connect_options
        self._idle: queue.LifoQueue = queue.LifoQueue(maxsize=size)
        self._lock = threading.Lock()
        self._closed = False
        self._created = 0
        self.stats = PoolStats()
        if prewarm:
            for _ in range(size):
                self._idle.put_nowait(self._connect())
                self._created += 1

    # -- lifecycle ---------------------------------------------------------
    def _connect(self) -> psycopg.Connection:
        kwargs: dict[str, Any] = {"autocommit": False}
        if self.connect_options:
            kwargs["options"] = self.connect_options
        return psycopg.connect(self.dsn, **kwargs)

    def _discard_and_replace(self) -> psycopg.Connection:
        """A broken connection is closed and a fresh one created in its slot."""
        return self._connect()

    # -- checkout ----------------------------------------------------------
    @contextmanager
    def acquire(self) -> Iterator[psycopg.Connection]:
        """Check out one connection exclusively; guarantees return.

        On exception the transaction is rolled back and, if the connection
        itself is unusable, it is replaced - so a failure never poisons the
        pool for the next caller.
        """
        if self._closed:
            raise PoolClosed("pool is closed")

        t0 = time.perf_counter()
        try:
            conn = self._idle.get(timeout=self.acquire_timeout)
        except queue.Empty:
            self.stats.timeouts += 1
            raise PoolTimeout(
                f"no connection available within {self.acquire_timeout}s "
                f"(pool size {self.size})") from None
        wait_ms = (time.perf_counter() - t0) * 1000
        self.stats.acquisitions += 1
        self.stats.record_wait(wait_ms)

        healthy = True
        try:
            yield conn
            # A caller may swallow its own SQL error (`try: ... except: pass`),
            # in which case this generator resumes NORMALLY while the
            # transaction is already aborted. Committing that would either fail
            # or, worse, hand back a connection whose tx state is poisoned for
            # the next borrower. So the transaction status - not the presence of
            # an exception - decides between commit and rollback.
            status = conn.info.transaction_status
            if status == psycopg.pq.TransactionStatus.INERROR:
                healthy = self._safe_rollback(conn)
            elif status != psycopg.pq.TransactionStatus.IDLE:
                try:
                    conn.commit()
                except Exception:
                    healthy = self._safe_rollback(conn)
        except BaseException:
            healthy = self._safe_rollback(conn)
            raise
        finally:
            self.stats.leases_returned += 1
            if self._closed:
                _safe_close(conn)
            elif not healthy:
                _safe_close(conn)
                if not self._closed:
                    self._idle.put_nowait(self._discard_and_replace())
            else:
                self._idle.put_nowait(conn)

    def _safe_rollback(self, conn: psycopg.Connection) -> bool:
        """Roll back; return False if the connection is no longer usable."""
        try:
            if conn.closed:
                return False
            conn.rollback()
            self.stats.rollbacks += 1
            return True
        except Exception:
            return False

    # -- shutdown ----------------------------------------------------------
    def close(self) -> None:
        """Idempotent graceful shutdown: drain and close every idle connection."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        while True:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                break
            _safe_close(conn)

    def __enter__(self) -> "ConnectionPool":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- introspection -----------------------------------------------------
    def idle_count(self) -> int:
        return self._idle.qsize()

    def report(self) -> dict[str, Any]:
        return {
            "size": self.size,
            "acquire_timeout_s": self.acquire_timeout,
            "idle": self.idle_count(),
            **self.stats.as_dict(),
        }


def _safe_close(conn: psycopg.Connection) -> None:
    try:
        conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Pool sizing from the environment (brief 4.3 item 9)
# ---------------------------------------------------------------------------
def pool_config_from_env(default_size: int = 8) -> dict[str, Any]:
    """Read pool sizing from env vars with documented, bounded defaults.

    Deliberately ignores absurd values: a pool larger than the PostgreSQL
    `max_connections` budget turns a throughput problem into an outage, which is
    precisely the "hide the bottleneck with more connections" antipattern the
    brief forbids.
    """
    import os

    def _int(name: str, default: int, lo: int, hi: int) -> int:
        raw = os.environ.get(name)
        if raw is None or not raw.strip():
            return default
        try:
            v = int(raw)
        except ValueError:
            return default
        if v < lo or v > hi:
            raise ValueError(f"{name}={v} outside allowed range [{lo}, {hi}]")
        return v

    def _float(name: str, default: float) -> float:
        raw = os.environ.get(name)
        if raw is None or not raw.strip():
            return default
        try:
            return float(raw)
        except ValueError:
            return default

    return {
        "size": _int("DATAMIND_POOL_SIZE", default_size, 1, 64),
        "acquire_timeout": _float("DATAMIND_POOL_TIMEOUT_S", 5.0),
    }

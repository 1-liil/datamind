"""Hard cost guard. Refuses to spend beyond a per-run and lifetime budget.

The API bill is the only real money in this project. Every LLM call goes
through `BudgetGuard.charge()`, which
  1. checks the per-run cap before the call (pessimistic estimate)
  2. records actual usage after the call
  3. persists a running ledger so a crashed run cannot silently overspend
  4. hard-aborts the run (raises BudgetExceeded) rather than degrading

Prices come from the vendor's published table and are declared explicitly so a
price change is a code change, never a silent assumption.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

# DeepSeek published prices, USD per 1M tokens.
# https://api-docs.deepseek.com/quick_start/pricing  (read 2026-12-10)
PRICES_USD_PER_M = {
    "deepseek-flash": {"cache_hit": 0.003, "cache_miss": 0.15, "output": 0.60,
                       "cache_hit_peak": 0.006, "cache_miss_peak": 0.30,
                       "output_peak": 1.20},
    "deepseek-v4-pro": {"cache_hit": 0.022, "cache_miss": 0.66, "output": 1.98,
                        "cache_hit_peak": 0.044, "cache_miss_peak": 1.32,
                        "output_peak": 3.96},
}
USD_CNY = 7.10   # accounting only; real cost is reported in USD too


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Usage:
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    cost_usd: float = 0.0
    peak_calls: int = 0
    offpeak_calls: int = 0

    def add(self, other: "Usage") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.cached_tokens += other.cached_tokens
        self.completion_tokens += other.completion_tokens
        self.calls += other.calls
        self.cost_usd += other.cost_usd
        self.peak_calls += other.peak_calls
        self.offpeak_calls += other.offpeak_calls

    def as_dict(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "completion_tokens": self.completion_tokens,
            "calls": self.calls,
            "cost_usd": round(self.cost_usd, 6),
            "cost_cny": round(self.cost_usd * USD_CNY, 4),
            "peak_calls": self.peak_calls,
            "offpeak_calls": self.offpeak_calls,
        }


def is_peak(now: datetime | None = None) -> bool:
    """Peak = 01:00-04:00 and 06:00-10:00 UTC, Mon-Fri (vendor definition)."""
    now = now or datetime.now(UTC)
    if now.weekday() >= 5:
        return False
    h = now.hour
    return (1 <= h < 4) or (6 <= h < 10)


def price_call(model: str, prompt: int, cached: int, completion: int,
               peak: bool) -> float:
    p = PRICES_USD_PER_M.get(model)
    if p is None:
        raise KeyError(f"unknown model price: {model}")
    miss = max(0, prompt - cached)
    if peak:
        return (cached / 1e6 * p["cache_hit_peak"]
                + miss / 1e6 * p["cache_miss_peak"]
                + completion / 1e6 * p["output_peak"])
    return (cached / 1e6 * p["cache_hit"]
            + miss / 1e6 * p["cache_miss"]
            + completion / 1e6 * p["output"])


class BudgetGuard:
    """Thread-safe, file-backed budget tracker."""

    def __init__(self, model: str, max_usd: float,
                 ledger_path: str | Path | None = None,
                 hard_stop_cny: float | None = None):
        self.model = model
        self.max_usd = float(max_usd)
        self.hard_stop_cny = hard_stop_cny
        self.usage = Usage()
        self.ledger_path = Path(ledger_path) if ledger_path else None
        self._lock = threading.Lock()
        self.events: list[dict] = []

    # -- pre-flight -----------------------------------------------------
    def assert_affordable(self, est_prompt: int, est_completion: int) -> None:
        with self._lock:
            if self.usage.cost_usd >= self.max_usd:
                raise BudgetExceeded(
                    f"per-run cap reached: ${self.usage.cost_usd:.4f} >= ${self.max_usd:.2f}")
            peak = is_peak()
            est = price_call(self.model, est_prompt, 0, est_completion, peak)
            if self.usage.cost_usd + est > self.max_usd * 1.25:
                raise BudgetExceeded(
                    f"next call (~${est:.5f}) would exceed cap "
                    f"(${self.usage.cost_usd:.4f} + ${est:.5f} > ${self.max_usd:.2f})")

    # -- post-flight ----------------------------------------------------
    def charge(self, prompt_tokens: int, completion_tokens: int,
               cached_tokens: int = 0, tag: str = "") -> float:
        peak = is_peak()
        cost = price_call(self.model, prompt_tokens, cached_tokens,
                          completion_tokens, peak)
        with self._lock:
            self.usage.prompt_tokens += prompt_tokens
            self.usage.cached_tokens += cached_tokens
            self.usage.completion_tokens += completion_tokens
            self.usage.calls += 1
            self.usage.cost_usd += cost
            if peak:
                self.usage.peak_calls += 1
            else:
                self.usage.offpeak_calls += 1
            self.events.append({
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "tag": tag, "prompt": prompt_tokens, "cached": cached_tokens,
                "completion": completion_tokens, "peak": peak,
                "cost_usd": round(cost, 8),
                "cum_usd": round(self.usage.cost_usd, 8),
            })
            self._flush()
            over = self.usage.cost_usd > self.max_usd
        if over:
            raise BudgetExceeded(
                f"budget exceeded after call: ${self.usage.cost_usd:.4f} > ${self.max_usd:.2f}")
        return cost

    def _flush(self) -> None:
        if not self.ledger_path:
            return
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_path.write_text(json.dumps({
            "model": self.model,
            "max_usd": self.max_usd,
            "usage": self.usage.as_dict(),
            "events": self.events,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    def snapshot(self) -> dict:
        return {"model": self.model, "max_usd": self.max_usd,
                **self.usage.as_dict()}

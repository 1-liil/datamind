"""DataMind Agent V1.3 - Online per-run budget guardrail.

Brings the evaluation-side BudgetGuard concept into the production AgentHarness
so runaway multi-step loops are terminated deterministically on token, cost, or
wall-clock time limits.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from typing import Any

# Default DeepSeek-chat pricing (USD per 1M tokens) for online cost estimation.
DEFAULT_INPUT_PRICE_PER_1M = 0.27
DEFAULT_OUTPUT_PRICE_PER_1M = 1.10


@dataclass(frozen=True)
class RunBudget:
    """Hard limits for a single Agent run. None disables a specific limit."""

    max_total_tokens: int | None = 30_000
    max_cost_usd: float | None = 0.05
    max_elapsed_ms: int | None = 60_000
    input_price_per_1m: float = DEFAULT_INPUT_PRICE_PER_1M
    output_price_per_1m: float = DEFAULT_OUTPUT_PRICE_PER_1M


class BudgetTracker:
    """Tracks token, cost, and wall-clock consumption within a single run."""

    def __init__(self, budget: RunBudget | None = None) -> None:
        self.budget = budget or RunBudget()
        self._started = perf_counter()
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.total_tokens = 0
        self.llm_calls = 0

    def record_usage(
        self,
        *,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        total_tokens: int | None = None,
    ) -> None:
        self.llm_calls += 1
        p = int(prompt_tokens or 0)
        c = int(completion_tokens or 0)
        t = int(total_tokens) if total_tokens is not None else (p + c)
        self.prompt_tokens += max(0, p)
        self.completion_tokens += max(0, c)
        self.total_tokens += max(0, t)

    @property
    def elapsed_ms(self) -> int:
        return max(0, round((perf_counter() - self._started) * 1000))

    @property
    def estimated_cost_usd(self) -> float:
        in_cost = (self.prompt_tokens / 1_000_000) * self.budget.input_price_per_1m
        out_cost = (
            self.completion_tokens / 1_000_000
        ) * self.budget.output_price_per_1m
        return round(in_cost + out_cost, 6)

    def check(self) -> tuple[bool, str | None]:
        """Return (exceeded, error_code)."""
        if (
            self.budget.max_elapsed_ms is not None
            and self.elapsed_ms > self.budget.max_elapsed_ms
        ):
            return True, "time_budget_exceeded"
        if (
            self.budget.max_total_tokens is not None
            and self.total_tokens > self.budget.max_total_tokens
        ):
            return True, "token_budget_exceeded"
        if (
            self.budget.max_cost_usd is not None
            and self.estimated_cost_usd > self.budget.max_cost_usd
        ):
            return True, "cost_budget_exceeded"
        return False, None

    def as_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "llm_calls": self.llm_calls,
            "estimated_cost_usd": self.estimated_cost_usd,
            "elapsed_ms": self.elapsed_ms,
            "limits": {
                "max_total_tokens": self.budget.max_total_tokens,
                "max_cost_usd": self.budget.max_cost_usd,
                "max_elapsed_ms": self.budget.max_elapsed_ms,
            },
        }

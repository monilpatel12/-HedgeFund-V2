"""Redis-backed daily LLM spend tracker.

Tracks accumulated LLM spend per calendar day (UTC) and enforces a configurable
daily budget ceiling. All costs are stored in USD.

Key design decisions:
- Day boundary is UTC midnight to avoid timezone ambiguity across services.
- Redis key uses the format ``llm:spend:YYYY-MM-DD`` with a TTL of 25 hours so
  stale keys are cleaned up automatically.
- Costs are stored as strings with 6 decimal places of precision (sufficient for
  sub-cent accuracy on all current models).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pricing table (USD per million tokens)
# DeepSeek bills different rates at peak and off-peak hours; the peak rate is
# listed here so the daily ceiling is never under-counted.
# ---------------------------------------------------------------------------
COST_PER_MTOK: dict[str, dict[str, float]] = {
    # Zero-cost OpenRouter variants. Listed explicitly rather than left to the
    # unpriced fallback so they resolve to a real $0.00 instead of a warning.
    # These are rate limited per account, not per model - see the free tier
    # request caps in OpenRouter's rate limit docs.
    "nvidia/nemotron-3-super-120b-a12b:free": {
        "input": 0.0,
        "output": 0.0,
    },
    "dots-studio/dots-3-note-preview:free": {
        "input": 0.0,
        "output": 0.0,
    },
    "inclusionai/ling-3.0-flash-fin:free": {
        "input": 0.0,
        "output": 0.0,
    },
    "deepseek/deepseek-v4-flash-0731:free": {
        "input": 0.0,
        "output": 0.0,
    },
    # Paid equivalents of the two models above, if the free caps become limiting
    "inclusionai/ling-3.0-flash-fin": {
        "input": 0.06,
        "output": 0.18,
    },
    # DeepSeek — api-docs.deepseek.com/quick_start/pricing
    "deepseek-flash": {
        "input": 0.30,    # $0.30 / M input tokens (cache miss, peak)
        "output": 1.20,   # $1.20 / M output tokens (peak)
    },
    "deepseek-v4-pro": {
        "input": 1.32,
        "output": 3.96,
    },
    # OpenRouter — openrouter.ai/qwen/qwen3.6-plus
    "qwen/qwen3.6-plus": {
        "input": 0.325,
        "output": 1.95,
    },
    "qwen/qwen3.6-plus-preview": {
        "input": 0.325,
        "output": 1.95,
    },
    # OpenAI
    "gpt-4o": {
        "input": 2.50,    # $2.50 / M input tokens
        "output": 10.00,  # $10.00 / M output tokens
    },
    "gpt-4o-mini": {
        "input": 0.15,    # $0.15 / M input tokens
        "output": 0.60,   # $0.60 / M output tokens
    },
}

# Default daily spend ceiling in USD
DEFAULT_DAILY_LIMIT_USD: float = 10.0

# Redis key TTL: 25 hours ensures cleanup while surviving a brief clock drift
_KEY_TTL_SECONDS = 25 * 3600


def _today_key() -> str:
    """Return the Redis key for today's spend (UTC date)."""
    today = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    return f"llm:spend:{today}"


def calculate_call_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Calculate the USD cost of a completed LLM call.

    An unpriced model returns 0.0 rather than raising, because this runs after
    the API call has already been paid for — raising here would discard a
    successful completion and fail the whole agent pipeline. The tradeoff is
    that spend for an unpriced model goes untracked, so the daily ceiling stops
    protecting against it; the warning below is the signal to add it.

    Args:
        model: Model identifier, ideally present in ``COST_PER_MTOK``.
        input_tokens: Number of input tokens consumed.
        output_tokens: Number of output tokens generated.

    Returns:
        Cost in USD as a float, or 0.0 if *model* has no pricing entry.
    """
    pricing = COST_PER_MTOK.get(model)
    if pricing is None:
        logger.warning(
            "Model '%s' not in pricing table - recording $0.00 for this call "
            "and leaving it out of the daily budget. Known models: %s",
            model,
            sorted(COST_PER_MTOK),
        )
        return 0.0
    return (input_tokens * pricing["input"] + output_tokens * pricing["output"]) / 1_000_000


class SpendTracker:
    """Tracks and enforces the daily LLM spend budget using Redis.

    Args:
        redis_client: A synchronous or async Redis client instance. Expected to
            support ``get``, ``incrbyfloat``, and ``expire`` methods. Pass a
            ``redis.Redis`` or ``redis.asyncio.Redis`` instance.
        daily_limit_usd: Maximum allowed spend per UTC calendar day.
    """

    def __init__(
        self,
        redis_client: Any,
        daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
    ) -> None:
        self._redis = redis_client
        self.daily_limit_usd = daily_limit_usd

    # ------------------------------------------------------------------
    # Synchronous interface
    # ------------------------------------------------------------------

    def get_current_spend(self) -> float:
        """Return the accumulated spend today (USD). Returns 0.0 if no spend yet."""
        raw = self._redis.get(_today_key())
        return float(raw) if raw is not None else 0.0

    def check_budget(self, projected_cost_usd: float = 0.0) -> tuple[bool, float]:
        """Check whether a call costing *projected_cost_usd* is within budget.

        Args:
            projected_cost_usd: Estimated cost of the upcoming call.

        Returns:
            ``(within_budget, remaining_usd)`` tuple.
        """
        current = self.get_current_spend()
        remaining = self.daily_limit_usd - current
        within = (current + projected_cost_usd) <= self.daily_limit_usd
        return within, remaining

    def record_spend(self, cost_usd: float) -> float:
        """Atomically add *cost_usd* to today's spend counter.

        Sets a TTL on the Redis key to ensure automatic expiry.

        Returns:
            The new running total for today (USD).
        """
        key = _today_key()
        new_total = self._redis.incrbyfloat(key, cost_usd)
        # Refresh TTL on every write so the key lives at least another 25 h
        self._redis.expire(key, _KEY_TTL_SECONDS)
        logger.info(
            "LLM spend recorded: +$%.6f, daily total: $%.6f / $%.2f limit",
            cost_usd,
            float(new_total),
            self.daily_limit_usd,
        )
        return float(new_total)

    def get_daily_summary(self) -> dict[str, float]:
        """Return a summary dict with current spend, limit, and remaining budget."""
        current = self.get_current_spend()
        return {
            "current_spend_usd": current,
            "daily_limit_usd": self.daily_limit_usd,
            "remaining_usd": max(0.0, self.daily_limit_usd - current),
            "utilisation_pct": (current / self.daily_limit_usd * 100) if self.daily_limit_usd > 0 else 0.0,
        }

    # ------------------------------------------------------------------
    # Async interface
    # ------------------------------------------------------------------

    async def async_get_current_spend(self) -> float:
        """Async variant of ``get_current_spend``."""
        raw = await self._redis.get(_today_key())
        return float(raw) if raw is not None else 0.0

    async def async_check_budget(self, projected_cost_usd: float = 0.0) -> tuple[bool, float]:
        """Async variant of ``check_budget``."""
        current = await self.async_get_current_spend()
        remaining = self.daily_limit_usd - current
        within = (current + projected_cost_usd) <= self.daily_limit_usd
        return within, remaining

    async def async_record_spend(self, cost_usd: float) -> float:
        """Async variant of ``record_spend``."""
        key = _today_key()
        new_total = await self._redis.incrbyfloat(key, cost_usd)
        await self._redis.expire(key, _KEY_TTL_SECONDS)
        logger.info(
            "LLM spend recorded: +$%.6f, daily total: $%.6f / $%.2f limit",
            cost_usd,
            float(new_total),
            self.daily_limit_usd,
        )
        return float(new_total)

    async def async_get_daily_summary(self) -> dict[str, float]:
        """Async variant of ``get_daily_summary``."""
        current = await self.async_get_current_spend()
        return {
            "current_spend_usd": current,
            "daily_limit_usd": self.daily_limit_usd,
            "remaining_usd": max(0.0, self.daily_limit_usd - current),
            "utilisation_pct": (current / self.daily_limit_usd * 100) if self.daily_limit_usd > 0 else 0.0,
        }

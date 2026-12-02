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

from app.core.config import get_settings
from app.core.llm_config import MODEL_CATALOG, get_model_price

logger = logging.getLogger(__name__)

# Default daily spend ceiling in USD (LLM_DAILY_CAP_USD)
DEFAULT_DAILY_LIMIT_USD: float = get_settings().llm_daily_cap_usd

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
        model: Model identifier, ideally priced in ``MODEL_CATALOG``
            (``app/core/llm_config.py``).
        input_tokens: Number of input tokens consumed.
        output_tokens: Number of output tokens generated.

    Returns:
        Cost in USD as a float, or 0.0 if *model* has no pricing entry.
    """
    price = get_model_price(model)
    if price is None:
        logger.warning(
            "Model '%s' not in pricing table - recording $0.00 for this call "
            "and leaving it out of the daily budget. Known models: %s",
            model,
            sorted(MODEL_CATALOG),
        )
        return 0.0
    # Single input rate: the cache-miss price (the only input price recorded so far).
    return (input_tokens * price.input_cache_miss + output_tokens * price.output) / 1_000_000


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

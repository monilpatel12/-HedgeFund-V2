"""Redis-backed LLM spend tracker with daily and monthly caps.

Tracks accumulated LLM spend per UTC calendar day and per UTC calendar month and enforces both
caps. All costs are stored in USD.

Key design decisions:
- Day and month boundaries are UTC to avoid timezone ambiguity across services.
- Keys are ``llm:spend:YYYY-MM-DD`` (25-hour TTL) and ``llm:spend:month:YYYY-MM`` (40-day TTL).
- Calls are gated by reserve-then-settle: the estimated cost is added to both counters with
  INCRBYFLOAT before the call (and rolled back if that crosses a cap), then corrected to the actual
  cost afterwards. Increment-then-check is atomic per counter, so parallel calls cannot jointly
  overshoot a cap by more than the gap between estimate and actual.
- Free models (price 0.0) reserve nothing and are never blocked by the caps.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.config import get_settings
from app.core.llm_config import get_model_price
from app.llm.exceptions import BudgetExceededError, UnknownModelError
from app.llm.limiter import estimate_prompt_tokens

logger = logging.getLogger(__name__)

# Default daily spend ceiling in USD (LLM_DAILY_CAP_USD)
DEFAULT_DAILY_LIMIT_USD: float = get_settings().llm_daily_cap_usd

# Redis key TTL: 25 hours ensures cleanup while surviving a brief clock drift
_KEY_TTL_SECONDS = 25 * 3600
_MONTH_KEY_TTL_SECONDS = 40 * 86_400
# INCRBYFLOAT accumulates binary rounding error; a call landing exactly on the cap must still pass.
_CAP_TOLERANCE_USD = 1e-9


def _today_key() -> str:
    """Return the Redis key for today's spend (UTC date)."""
    today = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    return f"llm:spend:{today}"


def _month_key() -> str:
    """Return the Redis key for this month's spend (UTC)."""
    month = datetime.now(tz=timezone.utc).strftime("%Y-%m")
    return f"llm:spend:month:{month}"


def calculate_call_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Calculate the USD cost of an LLM call from its token counts.

    Raises UnknownModelError for a model without a price in ``MODEL_CATALOG``
    (``app/core/llm_config.py``): its spend could not be counted against the caps. Callers check
    the price before making a request, so this never discards a completed call.
    """
    price = get_model_price(model)
    if price is None:
        raise UnknownModelError(model)
    # Single input rate: the cache-miss price (the only input price recorded so far).
    return (input_tokens * price.input_cache_miss + output_tokens * price.output) / 1_000_000


def estimate_call_cost(model: str, system: str, messages: list[dict[str, str]], max_tokens: int) -> float:
    """Upper-bound-ish cost of a call before it is made: prompt characters / 4 in, max_tokens out.

    Raises UnknownModelError for an unpriced model.
    """
    return calculate_call_cost(model, estimate_prompt_tokens(system, messages), max_tokens)


def is_free(model: str) -> bool:
    """True for a priced model whose input and output both cost nothing."""
    price = get_model_price(model)
    return price is not None and price.input_cache_miss == 0.0 and price.output == 0.0


@dataclass(frozen=True)
class SpendReservation:
    """An estimated cost already added to the day and month counters, awaiting settlement."""

    amount_usd: float
    day_key: str
    month_key: str


class SpendTracker:
    """Tracks and enforces the daily and monthly LLM spend caps using Redis.

    Args:
        redis_client: A synchronous or async Redis client instance. Expected to
            support ``get``, ``incrbyfloat``, and ``expire`` methods. Pass a
            ``redis.Redis`` or ``redis.asyncio.Redis`` instance.
        daily_limit_usd: Maximum allowed spend per UTC calendar day.
        monthly_limit_usd: Maximum allowed spend per UTC calendar month (LLM_MONTHLY_CAP_USD if None).
            Only the async reserve/settle interface enforces it.
    """

    def __init__(
        self,
        redis_client: Any,
        daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
        monthly_limit_usd: float | None = None,
    ) -> None:
        self._redis = redis_client
        self.daily_limit_usd = daily_limit_usd
        self.monthly_limit_usd = (
            get_settings().llm_monthly_cap_usd if monthly_limit_usd is None else monthly_limit_usd
        )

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

    async def async_get_month_spend(self) -> float:
        """Accumulated spend this UTC month (USD)."""
        raw = await self._redis.get(_month_key())
        return float(raw) if raw is not None else 0.0

    async def async_over_cap(self) -> str | None:
        """"daily" or "monthly" if that cap is used up, else None."""
        if await self.async_get_current_spend() >= self.daily_limit_usd - _CAP_TOLERANCE_USD:
            return "daily"
        if await self.async_get_month_spend() >= self.monthly_limit_usd - _CAP_TOLERANCE_USD:
            return "monthly"
        return None

    async def async_can_afford(self, amount_usd: float) -> bool:
        """Non-binding peek: would a call costing amount_usd fit under both caps right now?"""
        if amount_usd <= 0:
            return True
        day = await self.async_get_current_spend()
        month = await self.async_get_month_spend()
        return (
            day + amount_usd <= self.daily_limit_usd + _CAP_TOLERANCE_USD
            and month + amount_usd <= self.monthly_limit_usd + _CAP_TOLERANCE_USD
        )

    async def async_reserve(self, amount_usd: float) -> SpendReservation:
        """Add an estimated cost to today's and this month's spend, or raise BudgetExceededError.

        The increment happens first and is rolled back if it crosses a cap, so two parallel calls
        cannot both fit into the last of the budget. A zero amount (free model) reserves nothing.
        """
        day_key, month_key = _today_key(), _month_key()
        reservation = SpendReservation(amount_usd, day_key, month_key)
        if amount_usd <= 0:
            return reservation

        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incrbyfloat(day_key, amount_usd)
            pipe.expire(day_key, _KEY_TTL_SECONDS)
            pipe.incrbyfloat(month_key, amount_usd)
            pipe.expire(month_key, _MONTH_KEY_TTL_SECONDS)
            day_total, _, month_total, _ = await pipe.execute()

        for period, total, limit in (
            ("daily", float(day_total), self.daily_limit_usd),
            ("monthly", float(month_total), self.monthly_limit_usd),
        ):
            if total > limit + _CAP_TOLERANCE_USD:
                await self._adjust(reservation, -amount_usd)
                raise BudgetExceededError(
                    current_spend_usd=total - amount_usd,
                    limit_usd=limit,
                    projected_cost_usd=amount_usd,
                    period=period,
                )
        return reservation

    async def async_settle(self, reservation: SpendReservation, actual_usd: float) -> None:
        """Replace a reservation's estimate with the actual cost (0.0 if no request was billed)."""
        delta = actual_usd - reservation.amount_usd
        if delta != 0:
            await self._adjust(reservation, delta)
        if actual_usd > 0:
            logger.info(
                "LLM spend recorded: $%.6f (reserved $%.6f), daily cap $%.2f, monthly cap $%.2f",
                actual_usd, reservation.amount_usd, self.daily_limit_usd, self.monthly_limit_usd,
            )

    async def _adjust(self, reservation: SpendReservation, delta_usd: float) -> None:
        # The reservation's own keys: a call that straddles midnight settles against the day it reserved.
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incrbyfloat(reservation.day_key, delta_usd)
            pipe.expire(reservation.day_key, _KEY_TTL_SECONDS)
            pipe.incrbyfloat(reservation.month_key, delta_usd)
            pipe.expire(reservation.month_key, _MONTH_KEY_TTL_SECONDS)
            await pipe.execute()

    async def async_get_daily_summary(self) -> dict[str, float]:
        """Async variant of ``get_daily_summary``."""
        current = await self.async_get_current_spend()
        return {
            "current_spend_usd": current,
            "daily_limit_usd": self.daily_limit_usd,
            "remaining_usd": max(0.0, self.daily_limit_usd - current),
            "utilisation_pct": (current / self.daily_limit_usd * 100) if self.daily_limit_usd > 0 else 0.0,
        }

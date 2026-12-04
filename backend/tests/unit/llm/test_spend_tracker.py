import asyncio
import logging
from datetime import UTC, datetime

import fakeredis
import pytest

from app.core.config import get_settings
from app.llm import spend_tracker
from app.llm.exceptions import BudgetExceededError, UnknownModelError
from app.llm.spend_tracker import DEFAULT_DAILY_LIMIT_USD, SpendTracker, calculate_call_cost

TODAY = datetime(2026, 12, 2, 23, 59, 59, tzinfo=UTC)
TOMORROW = datetime(2026, 12, 3, 0, 0, 1, tzinfo=UTC)
TODAY_KEY = "llm:spend:2026-12-02"
TTL_SECONDS = 25 * 3600


class _Clock:
    """Replaces spend_tracker.datetime so the day key does not depend on the real date."""

    def __init__(self, now: datetime) -> None:
        self.current = now

    def now(self, tz=None) -> datetime:
        assert tz is UTC
        return self.current


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock(TODAY)
    monkeypatch.setattr(spend_tracker, "datetime", fake)
    return fake


@pytest.fixture
def redis_sync() -> fakeredis.FakeRedis:
    return fakeredis.FakeRedis()


@pytest.fixture
def redis_async() -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis()


# --- calculate_call_cost ---


def test_cost_for_deepseek_flash() -> None:
    # $0.30 / 1M input, $1.20 / 1M output: 1,000 * 0.30 + 500 * 1.20 = 900 -> $0.0009
    assert calculate_call_cost("deepseek-flash", 1_000, 500) == pytest.approx(0.0009)


def test_cost_for_gpt_4o() -> None:
    # $2.50 / 1M input, $10.00 / 1M output: 200,000 * 2.50 + 50,000 * 10.00 = 1,000,000 -> $1.00
    assert calculate_call_cost("gpt-4o", 200_000, 50_000) == pytest.approx(1.00)


def test_cost_scales_with_tokens() -> None:
    assert calculate_call_cost("deepseek-v4-pro", 1_000_000, 0) == pytest.approx(1.32)
    assert calculate_call_cost("deepseek-v4-pro", 0, 1_000_000) == pytest.approx(3.96)
    assert calculate_call_cost("deepseek-v4-pro", 0, 0) == 0.0


def test_free_model_costs_nothing() -> None:
    assert calculate_call_cost("moonshotai/kimi-k3.1-pro", 100_000, 100_000) == 0.0


def test_cache_hit_and_off_peak_rates_are_not_used() -> None:
    # Single input rate: every input token is billed at the cache-miss (peak) price.
    assert calculate_call_cost("deepseek-flash", 1_000_000, 0) == pytest.approx(0.30)


def test_unpriced_model_raises() -> None:
    with pytest.raises(UnknownModelError, match="some-new-model") as excinfo:
        calculate_call_cost("some-new-model", 1_000_000, 1_000_000)

    assert excinfo.value.model == "some-new-model"


def test_is_free() -> None:
    assert spend_tracker.is_free("moonshotai/kimi-k3.1-pro")
    assert not spend_tracker.is_free("deepseek-flash")
    assert not spend_tracker.is_free("some-new-model")


def test_priced_model_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.llm.spend_tracker"):
        calculate_call_cost("deepseek-flash", 10, 10)

    assert caplog.records == []


# --- Cap value ---


def test_default_cap_comes_from_settings() -> None:
    assert get_settings().llm_daily_cap_usd == DEFAULT_DAILY_LIMIT_USD == 1.00
    assert SpendTracker(fakeredis.FakeRedis()).daily_limit_usd == 1.00


def test_cap_follows_llm_daily_cap_usd(reload_with_env) -> None:
    module = reload_with_env(spend_tracker, LLM_DAILY_CAP_USD="2.5")

    assert module.DEFAULT_DAILY_LIMIT_USD == 2.5
    assert module.SpendTracker(fakeredis.FakeRedis()).daily_limit_usd == 2.5


def test_explicit_cap_overrides_the_default() -> None:
    assert SpendTracker(fakeredis.FakeRedis(), daily_limit_usd=0.25).daily_limit_usd == 0.25


# --- Sync interface ---


def test_no_spend_yet(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync)

    assert tracker.get_current_spend() == 0.0
    assert tracker.check_budget() == (True, 1.0)


def test_spend_accumulates(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync)

    assert tracker.record_spend(0.25) == 0.25
    assert tracker.record_spend(0.5) == 0.75
    assert tracker.get_current_spend() == 0.75
    assert redis_sync.get(TODAY_KEY) == b"0.75"


def test_spend_is_shared_between_trackers_on_the_same_redis(clock, redis_sync) -> None:
    SpendTracker(redis_sync).record_spend(0.25)

    assert SpendTracker(redis_sync).get_current_spend() == 0.25


def test_record_sets_a_25_hour_ttl(clock, redis_sync) -> None:
    SpendTracker(redis_sync).record_spend(0.25)

    assert redis_sync.ttl(TODAY_KEY) == TTL_SECONDS


def test_call_exactly_at_the_cap_is_allowed(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync, daily_limit_usd=1.0)
    tracker.record_spend(0.75)

    assert tracker.check_budget(0.25) == (True, 0.25)


def test_call_over_the_cap_is_blocked(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync, daily_limit_usd=1.0)
    tracker.record_spend(0.75)

    within, remaining = tracker.check_budget(0.5)

    assert within is False
    assert remaining == 0.25


def test_spent_cap_blocks_even_a_free_call(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync, daily_limit_usd=1.0)
    tracker.record_spend(1.0)

    assert tracker.check_budget(0.0) == (True, 0.0)
    assert tracker.check_budget(0.000001)[0] is False


def test_record_spend_does_not_enforce_the_cap(clock, redis_sync) -> None:
    # NOTE: the cap is only checked before a call with an estimate; the real cost is recorded
    # unconditionally, so one expensive call can overshoot the cap (app/llm/spend_tracker.py:110-128).
    tracker = SpendTracker(redis_sync, daily_limit_usd=1.0)

    assert tracker.record_spend(1.5) == 1.5
    assert tracker.check_budget() == (False, -0.5)
    assert tracker.get_daily_summary()["remaining_usd"] == 0.0


def test_spend_resets_on_the_next_utc_day(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync, daily_limit_usd=1.0)
    tracker.record_spend(1.0)

    clock.current = TOMORROW

    assert tracker.get_current_spend() == 0.0
    assert tracker.check_budget(0.5) == (True, 1.0)
    assert redis_sync.get(TODAY_KEY) == b"1"


def test_zero_cap_blocks_any_positive_projection(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync, daily_limit_usd=0.0)

    assert tracker.check_budget(0.0)[0] is True
    assert tracker.check_budget(0.005)[0] is False
    assert tracker.get_daily_summary()["utilisation_pct"] == 0.0


def test_daily_summary(clock, redis_sync) -> None:
    tracker = SpendTracker(redis_sync, daily_limit_usd=2.0)
    tracker.record_spend(0.5)

    assert tracker.get_daily_summary() == {
        "current_spend_usd": 0.5,
        "daily_limit_usd": 2.0,
        "remaining_usd": 1.5,
        "utilisation_pct": 25.0,
    }


# --- Async interface ---


async def test_async_spend_accumulates(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async)

    assert await tracker.async_record_spend(0.25) == 0.25
    assert await tracker.async_record_spend(0.5) == 0.75
    assert await tracker.async_get_current_spend() == 0.75
    assert await redis_async.ttl(TODAY_KEY) == TTL_SECONDS


async def test_async_cap(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0)
    await tracker.async_record_spend(0.75)

    assert await tracker.async_check_budget(0.25) == (True, 0.25)
    assert await tracker.async_check_budget(0.5) == (False, 0.25)


MONTH_KEY = "llm:spend:month:2026-12"


async def test_reserve_adds_to_day_and_month(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0, monthly_limit_usd=10.0)

    reservation = await tracker.async_reserve(0.25)

    assert (reservation.day_key, reservation.month_key) == (TODAY_KEY, MONTH_KEY)
    assert float(await redis_async.get(TODAY_KEY)) == 0.25
    assert float(await redis_async.get(MONTH_KEY)) == 0.25
    assert await redis_async.ttl(MONTH_KEY) == 40 * 86_400


async def test_settle_replaces_the_estimate(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0, monthly_limit_usd=10.0)
    reservation = await tracker.async_reserve(0.25)

    await tracker.async_settle(reservation, 0.05)

    assert await tracker.async_get_current_spend() == pytest.approx(0.05)
    assert await tracker.async_get_month_spend() == pytest.approx(0.05)


async def test_settle_uses_the_reservation_day_after_midnight(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0, monthly_limit_usd=10.0)
    reservation = await tracker.async_reserve(0.25)
    clock.current = TOMORROW

    await tracker.async_settle(reservation, 0.0)

    assert float(await redis_async.get(TODAY_KEY)) == pytest.approx(0.0)
    assert await tracker.async_get_current_spend() == 0.0


async def test_reserve_over_the_daily_cap_is_refused_and_rolled_back(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0, monthly_limit_usd=10.0)
    await tracker.async_reserve(0.75)

    with pytest.raises(BudgetExceededError) as excinfo:
        await tracker.async_reserve(0.5)

    assert (excinfo.value.period, excinfo.value.limit_usd) == ("daily", 1.0)
    assert excinfo.value.current_spend_usd == pytest.approx(0.75)
    assert await tracker.async_get_current_spend() == pytest.approx(0.75)
    assert await tracker.async_get_month_spend() == pytest.approx(0.75)


async def test_reserve_over_the_monthly_cap_is_refused(clock, redis_async) -> None:
    await redis_async.set(MONTH_KEY, "9.9")
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0, monthly_limit_usd=10.0)

    with pytest.raises(BudgetExceededError) as excinfo:
        await tracker.async_reserve(0.2)

    assert (excinfo.value.period, excinfo.value.limit_usd) == ("monthly", 10.0)
    assert await tracker.async_get_month_spend() == pytest.approx(9.9)
    assert await tracker.async_get_current_spend() == pytest.approx(0.0)


async def test_reserve_exactly_to_the_cap_is_allowed(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=0.3, monthly_limit_usd=10.0)
    for _ in range(3):
        await tracker.async_reserve(0.1)  # 0.1 + 0.1 + 0.1 is 0.30000000000000004 in floating point

    assert await tracker.async_over_cap() == "daily"


async def test_zero_reservation_is_free_even_over_the_cap(clock, redis_async) -> None:
    await redis_async.set(TODAY_KEY, "5")
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0)

    reservation = await tracker.async_reserve(0.0)
    await tracker.async_settle(reservation, 0.0)

    assert reservation.amount_usd == 0.0
    assert await tracker.async_can_afford(0.0)
    assert await tracker.async_get_current_spend() == 5.0


async def test_parallel_reservations_never_overshoot(clock) -> None:
    server = fakeredis.FakeServer()
    trackers = [
        SpendTracker(fakeredis.FakeAsyncRedis(server=server), daily_limit_usd=1.0, monthly_limit_usd=10.0)
        for _ in range(10)
    ]

    async def one(tracker: SpendTracker) -> bool:
        try:
            await tracker.async_reserve(0.3)
        except BudgetExceededError:
            return False
        return True

    granted = await asyncio.gather(*(one(t) for t in trackers))

    assert sum(granted) == 3
    assert await trackers[0].async_get_current_spend() == pytest.approx(0.9)


async def test_can_afford_and_over_cap(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=1.0, monthly_limit_usd=10.0)
    await tracker.async_reserve(0.9)

    assert await tracker.async_can_afford(0.1)
    assert not await tracker.async_can_afford(0.2)
    assert await tracker.async_over_cap() is None

    await redis_async.set(MONTH_KEY, "10")
    assert await tracker.async_over_cap() == "monthly"


def test_monthly_cap_defaults_to_the_setting() -> None:
    assert SpendTracker(fakeredis.FakeRedis()).monthly_limit_usd == get_settings().llm_monthly_cap_usd == 18.0


async def test_async_daily_summary(clock, redis_async) -> None:
    tracker = SpendTracker(redis_async, daily_limit_usd=2.0)
    await tracker.async_record_spend(0.5)

    assert await tracker.async_get_daily_summary() == {
        "current_spend_usd": 0.5,
        "daily_limit_usd": 2.0,
        "remaining_usd": 1.5,
        "utilisation_pct": 25.0,
    }

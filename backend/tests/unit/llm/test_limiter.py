import asyncio
import math

import fakeredis
import pytest

from app.core.config import get_settings
from app.core.llm_config import MODEL_CATALOG, PROVIDER_RATE_LIMITS, ModelPrice, ModelSpec, RateLimits
from app.llm import limiter

T0 = 1_800_000_000.0
NVIDIA_MODELS = ["moonshotai/kimi-k3.1-pro", "nvidia/nemotron-3.5-super-vl-120b-a12b", "minimaxai/minimax-m3.1-flash"]
TEST_MODEL = "test/limited-model"


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def redis_async(server: fakeredis.FakeServer) -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(server=server)


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch):
    """Give TEST_MODEL (provider "google", which has no provider-wide quota) the given limits."""

    def _set(**kwargs: int) -> None:
        spec = ModelSpec(
            id=TEST_MODEL, provider="google", tier="free", price=ModelPrice(input_cache_miss=0.0, output=0.0),
            rate_limits=RateLimits(**kwargs),
        )
        monkeypatch.setitem(MODEL_CATALOG, TEST_MODEL, spec)

    return _set


async def _acquire(redis, est: int = 1, at: float = T0, model: str = TEST_MODEL, provider: str = "google"):
    return await limiter.try_acquire(redis, provider, model, est, now=at)


# --- Catalog ---


def test_nvidia_has_a_provider_wide_request_limit() -> None:
    assert set(PROVIDER_RATE_LIMITS) == {"nvidia"}
    assert PROVIDER_RATE_LIMITS["nvidia"] == RateLimits(rpm=40)


def test_estimate_is_a_quarter_of_the_prompt_plus_the_output_allowance() -> None:
    messages = [{"role": "user", "content": "x" * 300}, {"role": "assistant", "content": ""}]

    assert limiter.estimate_tokens("s" * 100, messages, 512) == 100 + 512


# --- Requests per minute ---


async def test_rpm_window_slides(redis_async, limits) -> None:
    limits(rpm=2)

    assert (await _acquire(redis_async, at=T0)).ok
    assert (await _acquire(redis_async, at=T0 + 10)).ok
    refused = await _acquire(redis_async, at=T0 + 20)
    assert not refused.ok
    assert refused.wait_seconds == pytest.approx(40)
    assert not (await _acquire(redis_async, at=T0 + 59.9)).ok

    assert (await _acquire(redis_async, at=T0 + 60)).ok
    assert not (await _acquire(redis_async, at=T0 + 65)).ok
    assert (await _acquire(redis_async, at=T0 + 70)).ok


async def test_a_refusal_reserves_nothing(redis_async, limits) -> None:
    limits(rpm=1)
    await _acquire(redis_async, at=T0)
    for second in range(1, 50):
        assert not (await _acquire(redis_async, at=T0 + second)).ok

    assert (await _acquire(redis_async, at=T0 + 60)).ok


# --- Requests per day ---


async def test_rpd_is_a_rolling_24_hours(redis_async, limits) -> None:
    limits(rpd=2)
    await _acquire(redis_async, at=T0)
    await _acquire(redis_async, at=T0 + 100)

    refused = await _acquire(redis_async, at=T0 + 3_600)

    assert refused.wait_seconds == pytest.approx(86_400 - 3_600)
    assert (await _acquire(redis_async, at=T0 + 86_400)).ok
    assert not (await _acquire(redis_async, at=T0 + 86_400 + 50)).ok


# --- Tokens ---


async def test_tpm_window_slides(redis_async, limits) -> None:
    limits(tpm=100)

    assert (await _acquire(redis_async, est=60, at=T0)).ok
    assert (await _acquire(redis_async, est=30, at=T0 + 10)).ok
    refused = await _acquire(redis_async, est=20, at=T0 + 20)
    assert not refused.ok
    assert refused.wait_seconds == pytest.approx(40)  # once the 60 from T0 expires, 30 + 20 fits
    assert (await _acquire(redis_async, est=10, at=T0 + 20)).ok  # 60 + 30 + 10 = 100 fits exactly

    assert (await _acquire(redis_async, est=50, at=T0 + 60)).ok


async def test_tpm_wait_drops_as_many_old_requests_as_needed(redis_async, limits) -> None:
    limits(tpm=100)
    await _acquire(redis_async, est=40, at=T0)
    await _acquire(redis_async, est=40, at=T0 + 5)
    await _acquire(redis_async, est=20, at=T0 + 10)

    refused = await _acquire(redis_async, est=70, at=T0 + 30)

    assert refused.wait_seconds == pytest.approx(35)  # T0 and T0+5 must both expire


async def test_tpd_is_a_rolling_24_hours(redis_async, limits) -> None:
    limits(tpd=1_000)
    await _acquire(redis_async, est=900, at=T0)

    assert (await _acquire(redis_async, est=200, at=T0 + 3_600)).wait_seconds == pytest.approx(86_400 - 3_600)
    assert (await _acquire(redis_async, est=200, at=T0 + 86_400)).ok


async def test_a_request_larger_than_the_token_limit_never_fits(redis_async, limits) -> None:
    limits(tpm=100)

    refused = await _acquire(redis_async, est=101)

    assert not refused.ok
    assert math.isinf(refused.wait_seconds)


async def test_record_usage_replaces_the_estimate(redis_async, limits) -> None:
    limits(tpm=100)
    acquired = await _acquire(redis_async, est=90, at=T0)

    await limiter.record_usage(redis_async, "google", TEST_MODEL, 10, reservation=acquired.reservation)

    assert (await _acquire(redis_async, est=90, at=T0 + 1)).ok
    assert not (await _acquire(redis_async, est=1, at=T0 + 2)).ok


async def test_record_usage_keeps_the_request_time(redis_async, limits) -> None:
    limits(tpm=100)
    acquired = await _acquire(redis_async, est=10, at=T0)

    await limiter.record_usage(redis_async, "google", TEST_MODEL, 100, now=T0 + 30, reservation=acquired.reservation)

    assert (await _acquire(redis_async, est=100, at=T0 + 60)).ok


async def test_record_usage_without_a_reservation_adds_tokens(redis_async, limits) -> None:
    limits(tpm=100)

    await limiter.record_usage(redis_async, "google", TEST_MODEL, 95, now=T0)

    assert not (await _acquire(redis_async, est=10, at=T0 + 1)).ok
    assert (await _acquire(redis_async, est=5, at=T0 + 1)).ok


async def test_tokens_are_not_tracked_without_a_token_limit(redis_async, limits) -> None:
    limits(rpm=10)
    acquired = await _acquire(redis_async, est=10_000_000)

    await limiter.record_usage(redis_async, "google", TEST_MODEL, 10_000_000, reservation=acquired.reservation)

    assert acquired.ok
    assert await redis_async.keys("*:tok") == []


async def test_the_slowest_violated_window_sets_the_wait(redis_async, limits) -> None:
    limits(rpm=1, tpm=100)
    await _acquire(redis_async, est=100, at=T0)
    await _acquire(redis_async, est=1, at=T0 + 50)  # refused: both windows are full

    refused = await _acquire(redis_async, est=1, at=T0 + 30)

    assert refused.wait_seconds == pytest.approx(30)


# --- Scopes ---


async def test_nvidia_limit_is_shared_by_all_its_models(redis_async) -> None:
    for i in range(40):
        assert (await _acquire(redis_async, model=NVIDIA_MODELS[i % 3], provider="nvidia", at=T0 + i * 0.1)).ok

    for model in NVIDIA_MODELS:
        refused = await _acquire(redis_async, model=model, provider="nvidia", at=T0 + 5)
        assert not refused.ok
        assert refused.wait_seconds == pytest.approx(55)

    assert (await _acquire(redis_async, model=NVIDIA_MODELS[0], provider="nvidia", at=T0 + 60)).ok


async def test_unlimited_models_are_always_granted_and_write_nothing(redis_async) -> None:
    for _ in range(100):
        assert (await _acquire(redis_async, model="deepseek-flash", provider="deepseek")).ok
    assert (await _acquire(redis_async, model="not-in-catalog", provider="openrouter")).ok

    assert await redis_async.keys("*") == []


async def test_window_keys_expire(redis_async, limits) -> None:
    limits(rpm=5, tpm=100)
    await _acquire(redis_async, est=5)

    for key in (f"llm:rl:model:google:{TEST_MODEL}:req", f"llm:rl:model:google:{TEST_MODEL}:tok"):
        assert 86_400 < await redis_async.ttl(key) <= 86_400 + 60


async def test_parallel_workers_never_overbook(server, limits, monkeypatch: pytest.MonkeyPatch) -> None:
    limits(rpm=10)
    reads = 0
    original = limiter._scope_wait

    async def read_then_yield(*args, **kwargs):
        # Yield between the read and the commit so other workers' transactions interleave with it.
        nonlocal reads
        reads += 1
        wait = await original(*args, **kwargs)
        await asyncio.sleep(0)
        return wait

    monkeypatch.setattr(limiter, "_scope_wait", read_then_yield)
    workers = [fakeredis.FakeAsyncRedis(server=server) for _ in range(5)]

    results = await asyncio.gather(*(_acquire(workers[i % 5], at=T0) for i in range(50)))

    assert sum(r.ok for r in results) == 10
    assert reads > 50  # conflicting transactions were retried
    assert await workers[0].zcard(f"llm:rl:model:google:{TEST_MODEL}:req") == 10


# --- Concurrency cap ---


async def test_semaphore_lease_expires(redis_async) -> None:
    assert await limiter.acquire_slot(redis_async, "a", cap=1, lease_seconds=10, now=T0)
    assert not await limiter.acquire_slot(redis_async, "b", cap=1, lease_seconds=10, now=T0 + 9.9)

    assert await limiter.acquire_slot(redis_async, "b", cap=1, lease_seconds=10, now=T0 + 10)
    assert await redis_async.zrange(limiter.CONCURRENCY_KEY, 0, -1) == [b"b"]


async def test_released_slot_is_free_again(redis_async) -> None:
    await limiter.acquire_slot(redis_async, "a", cap=1, lease_seconds=10, now=T0)

    await limiter.release_slot(redis_async, "a")

    assert await limiter.acquire_slot(redis_async, "b", cap=1, lease_seconds=10, now=T0 + 1)


async def test_concurrency_never_exceeds_the_cap_with_10_parallel_callers(server) -> None:
    cap = get_settings().llm_max_concurrency
    active = 0
    peak = 0
    finished = 0

    async def worker() -> None:
        nonlocal active, peak, finished
        async with limiter.concurrency_slot(fakeredis.FakeAsyncRedis(server=server)):
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
        finished += 1

    await asyncio.gather(*(worker() for _ in range(10)))

    assert cap == 4
    assert peak == cap
    assert finished == 10
    assert await fakeredis.FakeAsyncRedis(server=server).zcard(limiter.CONCURRENCY_KEY) == 0


async def test_slot_is_released_when_the_call_fails(redis_async) -> None:
    with pytest.raises(RuntimeError):
        async with limiter.concurrency_slot(redis_async):
            raise RuntimeError("boom")

    assert await redis_async.zcard(limiter.CONCURRENCY_KEY) == 0


async def test_lease_outlives_the_call_timeout(redis_async) -> None:
    async with limiter.concurrency_slot(redis_async, clock=lambda: T0):
        [(_, expiry)] = await redis_async.zrange(limiter.CONCURRENCY_KEY, 0, -1, withscores=True)

    assert expiry == T0 + get_settings().llm_call_timeout_seconds + 30


async def test_waiting_for_a_slot_gives_up(redis_async, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("LLM_LIMITER_MAX_WAIT_SECONDS", "0")
    get_settings.cache_clear()
    await limiter.acquire_slot(redis_async, "held", cap=1, lease_seconds=600)

    with pytest.raises(limiter.SlotTimeoutError):
        async with limiter.concurrency_slot(redis_async):
            pass

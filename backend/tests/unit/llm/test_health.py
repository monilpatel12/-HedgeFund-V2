import logging

import fakeredis
import httpx
import pytest

from app.core.config import get_settings
from app.llm import gateway, health
from app.llm.exceptions import LLMErrorKind
from app.llm.gateway import ModelStatus
from app.tasks import celery_app

PRIMARY = ("nvidia", "moonshotai/kimi-k3.1-pro")
SECOND = ("google", "gemini-3.5-flash-lite")
THIRD = ("nvidia", "minimaxai/minimax-m3.1-flash")
T0 = 1_700_000_000.0


@pytest.fixture
def chain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nv-test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test-key")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("AGENT_PROVIDER", PRIMARY[0])
    monkeypatch.setenv("AGENT_MODEL", PRIMARY[1])
    monkeypatch.setenv("LLM_FALLBACK_MODELS", f"{SECOND[0]}:{SECOND[1]},{THIRD[0]}:{THIRD[1]}")
    get_settings.cache_clear()


@pytest.fixture
def redis_async() -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis()


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_check_catalog_models_lists_only_providers_with_keys(chain_env) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "nvidia" in str(request.url):
            return httpx.Response(200, json={"data": [{"id": PRIMARY[1]}, {"id": THIRD[1]}]})
        if "googleapis" in str(request.url):
            return httpx.Response(200, json={"data": [{"id": f"models/{SECOND[1]}"}]})
        raise AssertionError(f"Unexpected URL: {request.url}")

    async with _mock_client(handler) as client:
        listings = await health.check_catalog_models(["nvidia", "google", "deepseek"], client=client)

    assert set(listings) == {"nvidia", "google"}
    assert listings["nvidia"] == {PRIMARY[1], THIRD[1]}
    assert listings["google"] == {SECOND[1]}
    assert len(seen_urls) == 2


async def test_run_health_check_marks_missing_and_clears_when_listed_again(
    chain_env, redis_async, caplog: pytest.LogCaptureFixture,
) -> None:
    listed_nvidia = [PRIMARY[1]]  # THIRD is missing initially

    def handler(request: httpx.Request) -> httpx.Response:
        if "nvidia" in str(request.url):
            return httpx.Response(200, json={"data": [{"id": m} for m in listed_nvidia]})
        return httpx.Response(200, json={"data": [{"id": SECOND[1]}]})

    with caplog.at_level(logging.INFO, logger=health.__name__):
        async with _mock_client(handler) as client:
            summary = await health.run_health_check(redis_async, client=client, now=T0)

    assert summary == {
        "last_checked_at": T0,
        "checked": 3,
        "missing": [f"{THIRD[0]}:{THIRD[1]}"],
        "provider_errors": {},
    }
    third_state = await gateway.get_state(redis_async, *THIRD)
    assert third_state.status is ModelStatus.UNAVAILABLE
    assert third_state.until == T0 + health.HEALTH_INTERVAL_SECONDS
    assert third_state.last_error_kind == LLMErrorKind.MODEL_GONE
    assert (await gateway.get_state(redis_async, *PRIMARY)).status is ModelStatus.OK
    assert any(r.levelno == logging.WARNING and THIRD[1] in r.getMessage() for r in caplog.records)
    assert any(r.levelno == logging.INFO and "checked=3 missing=1" in r.getMessage() for r in caplog.records)

    last = await health.get_last_health_check(redis_async)
    assert last == {"last_checked_at": T0, "missing": [f"{THIRD[0]}:{THIRD[1]}"]}

    # Now THIRD is listed again -> cleared to OK
    listed_nvidia.append(THIRD[1])
    async with _mock_client(handler) as client:
        summary2 = await health.run_health_check(redis_async, client=client, now=T0 + 60)

    assert summary2["missing"] == []
    assert (await gateway.get_state(redis_async, *THIRD)).status is ModelStatus.OK
    assert await health.get_last_health_check(redis_async) == {"last_checked_at": T0 + 60, "missing": []}


async def test_failing_list_call_marks_nothing_unavailable(chain_env, redis_async) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "nvidia" in str(request.url):
            return httpx.Response(503, text="service unavailable")
        raise httpx.ReadTimeout("timed out")

    async with _mock_client(handler) as client:
        summary = await health.run_health_check(redis_async, client=client, now=T0)

    assert summary["missing"] == []
    assert summary["provider_errors"] == {
        "nvidia": "HTTPStatusError(503)",
        "google": "ReadTimeout",
    }
    for entry in (PRIMARY, SECOND, THIRD):
        assert (await gateway.get_state(redis_async, *entry)).status is ModelStatus.OK


async def test_health_check_does_not_clear_active_rate_limit_cooldown(chain_env, redis_async) -> None:
    await gateway.mark_cooldown(redis_async, *PRIMARY, 120, LLMErrorKind.RATE_LIMIT, now=T0)

    def handler(request: httpx.Request) -> httpx.Response:
        if "nvidia" in str(request.url):
            return httpx.Response(200, json={"data": [{"id": PRIMARY[1]}, {"id": THIRD[1]}]})
        return httpx.Response(200, json={"data": [{"id": SECOND[1]}]})

    async with _mock_client(handler) as client:
        await health.run_health_check(redis_async, client=client, now=T0)

    state = await gateway.get_state(redis_async, *PRIMARY)
    assert state.status is ModelStatus.COOLDOWN


def test_beat_schedule_registers_llm_health_check() -> None:
    assert "app.tasks.llm_health_check" in celery_app.app.conf.include
    entry = celery_app.app.conf.beat_schedule["llm-health-check"]
    assert entry["task"] == "app.tasks.llm_health_check.run"
    assert entry["schedule"] == 6 * 3600

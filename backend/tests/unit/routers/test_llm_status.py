import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import fakeredis
import httpx
import pytest

from app.core.config import get_settings
from app.llm import gateway, health, limiter, spend_tracker
from app.llm.exceptions import LLMErrorKind
from app.main import app
from app.routers.llm import get_redis

PRIMARY = ("nvidia", "moonshotai/kimi-k3.1-pro")
SECOND = ("google", "gemini-3.5-flash-lite")
PAID = ("deepseek", "deepseek-flash")
SECRETS = {
    "NVIDIA_API_KEY": "nvapi-status-secret-1",
    "GEMINI_API_KEY": "gemini-status-secret-2",
    "DEEPSEEK_API_KEY": "deepseek-status-secret-3",
}


@pytest.fixture
def redis_async(monkeypatch: pytest.MonkeyPatch) -> Iterator[fakeredis.FakeAsyncRedis]:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AGENT_PROVIDER", PRIMARY[0])
    monkeypatch.setenv("AGENT_MODEL", PRIMARY[1])
    monkeypatch.setenv("LLM_FALLBACK_MODELS", f"{SECOND[0]}:{SECOND[1]},{PAID[0]}:{PAID[1]}")
    get_settings.cache_clear()
    monkeypatch.setattr(spend_tracker, "_today_key", lambda: "llm:spend:today")
    monkeypatch.setattr(spend_tracker, "_month_key", lambda: "llm:spend:month:now")

    fake = fakeredis.FakeAsyncRedis()

    async def override() -> AsyncIterator[Any]:
        yield fake

    app.dependency_overrides[get_redis] = override
    yield fake
    app.dependency_overrides.clear()


async def _get(path: str = "/api/v1/llm/status") -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


async def test_status_shape(redis_async) -> None:
    response = await _get()

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"mode", "degraded_reason", "last_checked_at", "missing_models", "spend", "chain"}
    assert body["mode"] == "normal"
    assert body["degraded_reason"] is None
    assert body["last_checked_at"] is None
    assert body["missing_models"] == []
    assert set(body["spend"]) == {"today_usd", "daily_cap_usd", "month_usd", "monthly_cap_usd"}
    assert [(e["provider"], e["model"]) for e in body["chain"]] == [PRIMARY, SECOND, PAID]
    for entry in body["chain"]:
        assert set(entry) == {
            "provider", "model", "free", "status", "until", "consecutive_failures", "last_error_kind",
            "usage", "provider_usage",
        }


async def test_status_reports_state_usage_and_spend(redis_async) -> None:
    now = time.time()
    await gateway.mark_cooldown(redis_async, *PRIMARY, 300, LLMErrorKind.RATE_LIMIT, now=now)
    await gateway.record_failure(redis_async, *PRIMARY, LLMErrorKind.TRANSIENT, now=now)
    for _ in range(3):
        await limiter.try_acquire(redis_async, *SECOND, 1_000, now=now)
    await spend_tracker.SpendTracker(redis_async).async_reserve(0.25)

    body = (await _get()).json()

    assert body["mode"] == "degraded"
    assert body["degraded_reason"].startswith(f"primary {PRIMARY[0]}:{PRIMARY[1]} cooling down until ")
    primary, second, paid = body["chain"]
    assert primary["status"] == "cooldown"
    assert primary["until"] is not None
    assert primary["consecutive_failures"] == 1
    assert primary["last_error_kind"] == "transient"
    assert primary["free"] is True
    assert primary["usage"]["limits"] == {"rpm": 40, "rpd": None, "tpm": None, "tpd": None}
    assert primary["usage"]["tokens_last_24h"] is None
    assert primary["provider_usage"]["limits"]["rpm"] == 40
    assert second["usage"] == {
        "requests_last_minute": 3,
        "requests_last_24h": 3,
        "tokens_last_minute": 3_000,
        "tokens_last_24h": 3_000,
        "limits": {"rpm": 15, "rpd": 500, "tpm": 250_000, "tpd": None},
    }
    assert second["provider_usage"] is None
    assert (second["status"], second["until"]) == ("ok", None)
    assert paid["free"] is False
    assert paid["usage"] is None  # no recorded quota, so not tracked
    assert body["spend"] == {"today_usd": 0.25, "daily_cap_usd": 1.0, "month_usd": 0.25, "monthly_cap_usd": 18.0}


async def test_an_expired_cooldown_shows_as_available(redis_async) -> None:
    now = time.time()
    await gateway.mark_cooldown(redis_async, *PRIMARY, 120, LLMErrorKind.TRANSIENT, now=now - 300, breaker=True)
    await gateway.record_failure(redis_async, *PRIMARY, LLMErrorKind.TRANSIENT, now=now - 300)

    body = (await _get()).json()

    primary = body["chain"][0]
    assert (primary["status"], primary["until"]) == ("ok", None)
    assert primary["consecutive_failures"] == 0  # the old error is outside the window
    assert primary["last_error_kind"] == "transient"
    assert body["mode"] == "normal"


async def test_status_contains_no_secrets(redis_async) -> None:
    await gateway.mark_unavailable(redis_async, *PRIMARY, 60, LLMErrorKind.AUTH)

    text = (await _get()).text.lower()

    for secret in SECRETS.values():
        assert secret not in text
    for word in ("api_key", "key", "secret", "authorization", "bearer", "base_url"):
        assert word not in text


async def test_status_with_nothing_available_is_cache_only(redis_async) -> None:
    for entry in (PRIMARY, SECOND, PAID):
        await gateway.mark_unavailable(redis_async, *entry, 3600, LLMErrorKind.MODEL_GONE)

    body = (await _get()).json()

    assert body["mode"] == "cache_only"
    assert body["degraded_reason"].startswith("no LLM model available")


async def test_status_reports_last_health_check_and_missing_models(redis_async) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "nvidia" in str(request.url):
            return httpx.Response(200, json={"data": []})  # PRIMARY missing
        if "googleapis" in str(request.url):
            return httpx.Response(200, json={"data": [{"id": SECOND[1]}]})
        return httpx.Response(200, json={"data": [{"id": PAID[1]}]})

    now = time.time()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await health.run_health_check(redis_async, client=client, now=now)

    body = (await _get()).json()

    assert body["last_checked_at"] is not None
    assert body["missing_models"] == [f"{PRIMARY[0]}:{PRIMARY[1]}"]
    assert body["mode"] == "degraded"

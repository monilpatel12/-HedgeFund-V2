"""LLM gateway status.

GET /api/v1/llm/status - mode, spend against the caps, and per-model state and usage for the
persona chain. Read-only; contains no keys or prompts.
"""
from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.core.redis_client import async_client
from app.llm import gateway, health, limiter
from app.llm.spend_tracker import SpendTracker, is_free

router = APIRouter(prefix="/api/v1/llm", tags=["llm"])


async def get_redis() -> AsyncIterator[Any]:
    client = async_client()
    try:
        yield client
    finally:
        await client.aclose()


class Limits(BaseModel):
    rpm: int | None
    rpd: int | None
    tpm: int | None
    tpd: int | None


class WindowUsage(BaseModel):
    requests_last_minute: int
    requests_last_24h: int
    tokens_last_minute: int | None
    tokens_last_24h: int | None
    limits: Limits


class ChainEntry(BaseModel):
    provider: str
    model: str
    free: bool
    status: str
    until: datetime | None
    # Transient errors within LLM_BREAKER_WINDOW_SECONDS (the breaker's count); a success resets it.
    consecutive_failures: int
    last_error_kind: str | None
    usage: WindowUsage | None
    provider_usage: WindowUsage | None


class Spend(BaseModel):
    today_usd: float
    daily_cap_usd: float
    month_usd: float
    monthly_cap_usd: float


class LLMStatus(BaseModel):
    mode: gateway.LLMMode
    degraded_reason: str | None
    last_checked_at: datetime | None
    missing_models: list[str]
    spend: Spend
    chain: list[ChainEntry]


@router.get("/status", response_model=LLMStatus)
async def llm_status(redis_client: Any = Depends(get_redis)) -> LLMStatus:
    """The persona chain's mode, spend, and per-model state and usage (rolling windows)."""
    now = time.time()
    report = await gateway.get_llm_mode_report(redis_client, "persona", now=now)
    last_check = await health.get_last_health_check(redis_client)
    tracker = SpendTracker(redis_client)

    entries = []
    for provider, model in gateway.resolve_chain("persona"):
        state = await gateway.get_state(redis_client, provider, model)
        usage = await limiter.get_usage(redis_client, provider, model, now=now)
        # Same test as routing: a cooldown whose end time has passed means the model is available.
        blocked = state.blocked(now)
        entries.append(ChainEntry(
            provider=provider,
            model=model,
            free=is_free(model),
            status=state.status.value if blocked else gateway.ModelStatus.OK.value,
            until=datetime.fromtimestamp(state.until, UTC) if blocked else None,
            consecutive_failures=await gateway.recent_failures(redis_client, provider, model, now=now),
            last_error_kind=state.last_error_kind,
            usage=usage["model"],
            provider_usage=usage["provider"],
        ))

    checked_ts = last_check["last_checked_at"]
    return LLMStatus(
        mode=report.mode,
        degraded_reason=report.degraded_reason,
        last_checked_at=datetime.fromtimestamp(checked_ts, UTC) if checked_ts is not None else None,
        missing_models=last_check["missing"],
        spend=Spend(
            today_usd=await tracker.async_get_current_spend(),
            daily_cap_usd=tracker.daily_limit_usd,
            month_usd=await tracker.async_get_month_spend(),
            monthly_cap_usd=tracker.monthly_limit_usd,
        ),
        chain=entries,
    )

"""Model catalog health check: verify configured chain models are listed by their providers.

Queries ``GET {base_url}/models`` for each provider that has an API key configured (no completions,
no spend). Used by the 6-hour Celery beat task ``app.tasks.llm_health_check.run`` and by
``backend/scripts/check_models.py``.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

from app.core.config import get_settings
from app.llm import gateway
from app.llm.exceptions import LLMErrorKind
from app.llm.gateway import ModelStatus
from app.llm.wrapper import PROVIDER_CONFIG

logger = logging.getLogger(__name__)

LIST_TIMEOUT_SECONDS = 20.0
HEALTH_INTERVAL_SECONDS = 6 * 3600
HEALTH_STATE_KEY = "llm:health:last_check"
_HEALTH_STATE_TTL_SECONDS = 7 * 86_400


async def listed_models(client: httpx.AsyncClient, provider: str, api_key: str) -> set[str] | str:
    """Model ids the provider lists at ``GET {base_url}/models``, or an error class string on failure."""
    url = PROVIDER_CONFIG[provider]["base_url"].rstrip("/") + "/models"
    try:
        resp = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
        resp.raise_for_status()
        data = resp.json().get("data", [])
    except httpx.HTTPStatusError as exc:
        return f"HTTPStatusError({exc.response.status_code})"
    except Exception as exc:  # noqa: BLE001 - report the class only, never response bodies or keys
        return type(exc).__name__
    return {str(m.get("id", "")).removeprefix("models/") for m in data if isinstance(m, dict)}


async def check_catalog_models(
    providers: list[str] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    list_timeout_seconds: float = LIST_TIMEOUT_SECONDS,
) -> dict[str, set[str] | str]:
    """Query ``GET {base_url}/models`` for each requested provider that has an API key configured.

    Returns ``{provider: set_of_model_ids}`` on success or ``{provider: error_class_str}`` on failure.
    Providers without an API key are omitted. Makes no completion calls.
    """
    settings = get_settings()
    target = list(dict.fromkeys(PROVIDER_CONFIG if providers is None else providers))
    with_keys = [(p, settings.api_key_for(p)) for p in target if p in PROVIDER_CONFIG]
    with_keys = [(p, key) for p, key in with_keys if key]
    if not with_keys:
        return {}

    if client is not None:
        return {p: await listed_models(client, p, key) for p, key in with_keys}

    async with httpx.AsyncClient(timeout=list_timeout_seconds) as http:
        return {p: await listed_models(http, p, key) for p, key in with_keys}


async def run_health_check(
    redis_client: Any,
    *,
    client: httpx.AsyncClient | None = None,
    now: float | None = None,
    interval_seconds: float = HEALTH_INTERVAL_SECONDS,
) -> dict[str, Any]:
    """Check every model in the persona chain against its provider's ``/models`` listing.

    - Models not listed by their provider are marked unavailable until the next check.
    - Models listed again (previously marked unavailable for ``model_gone``) are cleared to ok.
    - If a provider's list call fails (5xx, timeout, etc.), none of its models are marked unavailable.
    """
    now = time.time() if now is None else now
    chain = gateway.resolve_chain("persona")
    providers = list(dict.fromkeys(p for p, _ in chain))
    listings = await check_catalog_models(providers, client=client)

    missing: list[str] = []
    provider_errors: dict[str, str] = {}

    for provider, listing in listings.items():
        if not isinstance(listing, set):
            provider_errors[provider] = listing
            logger.warning(
                "LLM health check: listing %s/models failed (%s); leaving models unchanged", provider, listing,
            )

    for provider, model in chain:
        listing = listings.get(provider)
        if not isinstance(listing, set):
            continue
        if model not in listing:
            await gateway.mark_unavailable(
                redis_client, provider, model, interval_seconds, LLMErrorKind.MODEL_GONE, now=now,
            )
            missing.append(f"{provider}:{model}")
            logger.warning(
                "LLM health check: %s:%s not listed by provider; marked unavailable for %ds",
                provider, model, int(interval_seconds),
            )
        else:
            state = await gateway.get_state(redis_client, provider, model)
            if state.status is ModelStatus.UNAVAILABLE and state.last_error_kind == LLMErrorKind.MODEL_GONE:
                await gateway.mark_ok(redis_client, provider, model, now=now)

    payload = {"last_checked_at": now, "missing": missing}
    await redis_client.set(HEALTH_STATE_KEY, json.dumps(payload), ex=_HEALTH_STATE_TTL_SECONDS)

    logger.info(
        "LLM health check complete: checked=%d missing=%d provider_errors=%d",
        len(chain), len(missing), len(provider_errors),
    )
    return {
        "last_checked_at": now,
        "checked": len(chain),
        "missing": missing,
        "provider_errors": provider_errors,
    }


async def get_last_health_check(redis_client: Any) -> dict[str, Any]:
    """Read the last health check timestamp and missing-model list from Redis."""
    raw = await redis_client.get(HEALTH_STATE_KEY)
    if not raw:
        return {"last_checked_at": None, "missing": []}
    data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    return {
        "last_checked_at": data.get("last_checked_at"),
        "missing": list(data.get("missing") or []),
    }

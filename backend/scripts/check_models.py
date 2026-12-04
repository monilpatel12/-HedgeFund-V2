"""Model health check: is each configured chain model listed by its provider and answering?

Run inside the api container (working directory /app):

    python -m scripts.check_models  # list + one tiny call per model

Makes at most one tiny completion per configured model. Completions go through
app.llm.wrapper.llm_call so the spend gate still applies. Never prints keys or
response bodies. Exits 1 if the primary model does not answer.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time

import redis.asyncio as aioredis

from app.core.config import get_settings
from app.core.llm_config import MODEL_CATALOG
from app.llm.exceptions import LLMCallError
from app.llm.health import LIST_TIMEOUT_SECONDS, check_catalog_models
from app.llm.wrapper import PROVIDER_CONFIG, llm_call

PING_MAX_TOKENS = 32
# Interval used when a model has no recorded requests-per-minute limit.
DEFAULT_CALL_INTERVAL_SECONDS = 2.0
PACING_MARGIN_SECONDS = 1.0


def _configured_chain() -> list[tuple[str, str]]:
    settings = get_settings()
    chain = [(settings.agent_provider, settings.agent_model), *settings.fallback_models]
    seen: set[tuple[str, str]] = set()
    return [ref for ref in chain if not (ref in seen or seen.add(ref))]


def _call_interval(model: str) -> float:
    spec = MODEL_CATALOG.get(model)
    rpm = spec.rate_limits.rpm if spec and spec.rate_limits else None
    return (60.0 / rpm if rpm else DEFAULT_CALL_INTERVAL_SECONDS) + PACING_MARGIN_SECONDS


def _error_class(exc: BaseException) -> str:
    cause = exc.original_error if isinstance(exc, LLMCallError) and exc.original_error else exc
    status = getattr(cause, "status_code", None)
    return f"{type(cause).__name__}({status})" if status else type(cause).__name__


class _Pacer:
    """Spaces calls to the same provider by each model's per-minute limit."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}

    async def wait(self, provider: str, interval: float) -> None:
        last = self._last.get(provider)
        if last is not None:
            delay = interval - (time.monotonic() - last)
            if delay > 0:
                await asyncio.sleep(delay)

    def mark(self, provider: str) -> None:
        self._last[provider] = time.monotonic()


async def _one_call(redis_client, provider: str, model: str, max_tokens: int) -> tuple[bool, float, str]:
    start = time.monotonic()
    try:
        await llm_call(
            model=model,
            messages=[{"role": "user", "content": "Reply with the single word: ok"}],
            system="You are a connectivity check. Answer as briefly as possible.",
            redis_client=redis_client,
            provider=provider,  # type: ignore[arg-type]
            max_tokens=max_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - report the class only
        return False, time.monotonic() - start, _error_class(exc)
    return True, time.monotonic() - start, ""


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)] if rows else [len(h) for h in headers]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)))


async def main() -> int:
    settings = get_settings()
    chain = _configured_chain()
    primary = chain[0]
    redis_client = aioredis.from_url(settings.redis_url.get_secret_value())
    pacer = _Pacer()
    rows: list[list[str]] = []
    primary_ok = False

    providers = list(dict.fromkeys(p for p, _ in chain))
    keys = {p: settings.api_key_for(p) for p in providers}
    for p in providers:
        if not keys[p]:
            print(f"Skipping provider '{p}': {PROVIDER_CONFIG[p]['api_key_env']} is not set.")

    try:
        listings = await check_catalog_models(providers, list_timeout_seconds=LIST_TIMEOUT_SECONDS)

        for provider, model in chain:
            if not keys[provider]:
                rows.append([provider, model, "-", "skipped", "-", "no key"])
                continue
            listing = listings[provider]
            listed = ("yes" if model in listing else "no") if isinstance(listing, set) else f"? {listing}"
            await pacer.wait(provider, _call_interval(model))
            ok, latency, error = await _one_call(redis_client, provider, model, PING_MAX_TOKENS)
            pacer.mark(provider)
            rows.append([provider, model, listed, "yes" if ok else "no", f"{latency:.2f}s", error or "-"])
            if (provider, model) == primary:
                primary_ok = ok

        print()
        print(f"Primary: {primary[0]}:{primary[1]}")
        _print_table(["provider", "model", "listed", "call ok", "latency", "error"], rows)
    finally:
        await redis_client.aclose()

    return 0 if primary_ok else 1


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()
    sys.exit(asyncio.run(main()))

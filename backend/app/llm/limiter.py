"""Client-side rate limiting and a global concurrency cap, shared by all workers through Redis.

Rate limits are rolling windows (60 seconds and 24 hours) over requests and tokens, per model
(ModelSpec.rate_limits) and per provider (PROVIDER_RATE_LIMITS). Each scope keeps two sorted sets,
scored by request time:

    llm:rl:model:{provider}:{model}:req   one member per request
    llm:rl:model:{provider}:{model}:tok   one member "{id}:{tokens}" per request
    llm:rl:provider:{provider}:req / :tok the same, for provider-wide quotas

Token sets exist only for scopes with a tpm or tpd limit. try_acquire checks every window and, if all
have room, reserves the request and its estimated tokens in one WATCH/MULTI transaction, so parallel
workers cannot both take the last slot. record_usage then replaces the estimate with the real count.

The concurrency cap is a sorted set of leases (``llm:concurrency``) scored by expiry, so a worker that
dies mid-call frees its slot when the lease runs out.

This is an optimization that avoids spending requests the provider would refuse. A provider 429 still
puts the model in cooldown (gateway.py); the provider stays the source of truth.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from redis.exceptions import WatchError

from app.core.config import get_settings
from app.core.llm_config import MODEL_CATALOG, PROVIDER_RATE_LIMITS, RateLimits

logger = logging.getLogger(__name__)

MINUTE_SECONDS = 60.0
DAY_SECONDS = 86_400.0
_KEY_TTL_SECONDS = int(DAY_SECONDS) + 60
# Optimistic transactions retry on a conflicting write; after this many, report the scope as busy.
_MAX_TRANSACTION_RETRIES = 20
_CONTENTION_WAIT_SECONDS = 1.0

CONCURRENCY_KEY = "llm:concurrency"
# A lease must outlive the longest call (the request timeout) so a live call never loses its slot.
_LEASE_MARGIN_SECONDS = 30.0
_SLOT_POLL_SECONDS = 0.05
_SLOT_POLL_JITTER_SECONDS = 0.05


class SlotTimeoutError(Exception):
    """No concurrency slot freed up within LLM_LIMITER_MAX_WAIT_SECONDS."""


@dataclass(frozen=True)
class _Scope:
    prefix: str
    limits: RateLimits

    @property
    def requests_key(self) -> str:
        return f"{self.prefix}:req"

    @property
    def tokens_key(self) -> str:
        return f"{self.prefix}:tok"

    @property
    def tracks_tokens(self) -> bool:
        return self.limits.tpm is not None or self.limits.tpd is not None

    @property
    def keys(self) -> list[str]:
        return [self.requests_key, self.tokens_key] if self.tracks_tokens else [self.requests_key]


@dataclass(frozen=True)
class Reservation:
    """What try_acquire recorded, so record_usage can replace the token estimate."""

    request_id: str
    at: float
    est_tokens: int
    token_keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Acquisition:
    """try_acquire result. When refused, wait_seconds is the time until every window has room
    (math.inf if the request is larger than a token limit and can never fit)."""

    ok: bool
    wait_seconds: float = 0.0
    reservation: Reservation | None = None


def _has_limits(limits: RateLimits | None) -> bool:
    return limits is not None and any(v is not None for v in (limits.rpm, limits.rpd, limits.tpm, limits.tpd))


def _scopes(provider: str, model: str) -> list[_Scope]:
    spec = MODEL_CATALOG.get(model)
    model_limits = spec.rate_limits if spec else None
    provider_limits = PROVIDER_RATE_LIMITS.get(provider)
    scopes: list[_Scope] = []
    if model_limits is not None and _has_limits(model_limits):
        scopes.append(_Scope(f"llm:rl:model:{provider}:{model}", model_limits))
    if provider_limits is not None and _has_limits(provider_limits):
        scopes.append(_Scope(f"llm:rl:provider:{provider}", provider_limits))
    return scopes


def estimate_prompt_tokens(system: str, messages: list[dict[str, str]]) -> int:
    """Rough prompt size: characters / 4."""
    chars = len(system) + sum(len(m.get("content") or "") for m in messages)
    return chars // 4


def estimate_tokens(system: str, messages: list[dict[str, str]], max_tokens: int) -> int:
    """Rough request size: prompt characters / 4 plus the full output allowance."""
    return estimate_prompt_tokens(system, messages) + max_tokens


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _tokens_of(member: Any) -> int:
    return int(_text(member).rsplit(":", 1)[1])


def _request_wait(scores: list[float], limit: int | None, window: float, now: float) -> float:
    """Seconds until one more request fits in the window."""
    if limit is None:
        return 0.0
    live = sorted(s for s in scores if s > now - window)
    excess = len(live) + 1 - limit
    if excess <= 0:
        return 0.0
    if excess > len(live):
        return math.inf
    return live[excess - 1] + window - now


def _token_wait(entries: list[tuple[float, int]], limit: int | None, window: float, est: int, now: float) -> float:
    """Seconds until `est` more tokens fit in the window; inf if they never can."""
    if limit is None:
        return 0.0
    if est > limit:
        return math.inf
    live = sorted((s, t) for s, t in entries if s > now - window)
    total = sum(t for _, t in live)
    if total + est <= limit:
        return 0.0
    for score, tokens in live:
        total -= tokens
        if total + est <= limit:
            return score + window - now
    return math.inf  # unreachable: est <= limit fits once every entry has expired


async def _scope_wait(pipe: Any, scope: _Scope, est_tokens: int, now: float) -> float:
    limits = scope.limits
    requests = await pipe.zrangebyscore(scope.requests_key, now - DAY_SECONDS, "+inf", withscores=True)
    request_scores = [float(s) for _, s in requests]
    waits = [
        _request_wait(request_scores, limits.rpm, MINUTE_SECONDS, now),
        _request_wait(request_scores, limits.rpd, DAY_SECONDS, now),
    ]
    if scope.tracks_tokens:
        tokens = await pipe.zrangebyscore(scope.tokens_key, now - DAY_SECONDS, "+inf", withscores=True)
        entries = [(float(s), _tokens_of(m)) for m, s in tokens]
        waits.append(_token_wait(entries, limits.tpm, MINUTE_SECONDS, est_tokens, now))
        waits.append(_token_wait(entries, limits.tpd, DAY_SECONDS, est_tokens, now))
    return max(waits)


async def try_acquire(
    redis_client: Any, provider: str, model: str, est_tokens: int, now: float | None = None,
) -> Acquisition:
    """Reserve one request (and est_tokens, where token limits apply) if every window has room.

    Never blocks. A refusal carries wait_seconds until the slowest violated window frees up.
    """
    now = time.time() if now is None else now
    scopes = _scopes(provider, model)
    if not scopes:
        return Acquisition(ok=True)

    request_id = uuid.uuid4().hex
    keys = [k for scope in scopes for k in scope.keys]
    async with redis_client.pipeline(transaction=True) as pipe:
        for _ in range(_MAX_TRANSACTION_RETRIES):
            try:
                await pipe.watch(*keys)
                wait = max([await _scope_wait(pipe, scope, est_tokens, now) for scope in scopes])
                if wait > 0:
                    await pipe.unwatch()
                    return Acquisition(ok=False, wait_seconds=wait)
                pipe.multi()
                for scope in scopes:
                    pipe.zadd(scope.requests_key, {request_id: now})
                    if scope.tracks_tokens:
                        pipe.zadd(scope.tokens_key, {f"{request_id}:{est_tokens}": now})
                    for key in scope.keys:
                        pipe.zremrangebyscore(key, "-inf", now - DAY_SECONDS)
                        pipe.expire(key, _KEY_TTL_SECONDS)
                await pipe.execute()
            except WatchError:
                continue
            token_keys = [s.tokens_key for s in scopes if s.tracks_tokens]
            return Acquisition(ok=True, reservation=Reservation(request_id, now, est_tokens, token_keys))
    logger.warning("Rate limiter for %s:%s busy after %d retries", provider, model, _MAX_TRANSACTION_RETRIES)
    return Acquisition(ok=False, wait_seconds=_CONTENTION_WAIT_SECONDS)


async def record_usage(  # noqa: PLR0913 - reservation is optional bookkeeping on top of the spec'd API
    redis_client: Any,
    provider: str,
    model: str,
    tokens: int,
    now: float | None = None,
    *,
    reservation: Reservation | None = None,
) -> None:
    """Record the real token count of a finished request.

    With the reservation from try_acquire, its estimate is replaced (keeping the request time);
    without one, the tokens are added at `now`. Scopes without token limits are not touched.
    """
    if reservation is not None:
        if not reservation.token_keys:
            return
        old = f"{reservation.request_id}:{reservation.est_tokens}"
        new = f"{reservation.request_id}:{tokens}"
        async with redis_client.pipeline(transaction=True) as pipe:
            for key in reservation.token_keys:
                pipe.zrem(key, old)
                pipe.zadd(key, {new: reservation.at})
            await pipe.execute()
        return

    now = time.time() if now is None else now
    member = f"{uuid.uuid4().hex}:{tokens}"
    async with redis_client.pipeline(transaction=True) as pipe:
        for scope in _scopes(provider, model):
            if scope.tracks_tokens:
                pipe.zadd(scope.tokens_key, {member: now})
                pipe.expire(scope.tokens_key, _KEY_TTL_SECONDS)
        await pipe.execute()


async def _scope_usage(redis_client: Any, scope: _Scope, now: float) -> dict[str, Any]:
    requests = await redis_client.zrangebyscore(scope.requests_key, now - DAY_SECONDS, "+inf", withscores=True)
    request_times = [float(s) for _, s in requests]
    usage: dict[str, Any] = {
        "requests_last_minute": sum(t > now - MINUTE_SECONDS for t in request_times),
        "requests_last_24h": len(request_times),
        "tokens_last_minute": None,
        "tokens_last_24h": None,
        "limits": {"rpm": scope.limits.rpm, "rpd": scope.limits.rpd, "tpm": scope.limits.tpm, "tpd": scope.limits.tpd},
    }
    if scope.tracks_tokens:
        tokens = await redis_client.zrangebyscore(scope.tokens_key, now - DAY_SECONDS, "+inf", withscores=True)
        entries = [(float(s), _tokens_of(m)) for m, s in tokens]
        usage["tokens_last_minute"] = sum(t for s, t in entries if s > now - MINUTE_SECONDS)
        usage["tokens_last_24h"] = sum(t for _, t in entries)
    return usage


async def get_usage(redis_client: Any, provider: str, model: str, now: float | None = None) -> dict[str, Any]:
    """Read-only usage against recorded limits: {"model": ..., "provider": ...}, each None when that
    scope has no recorded limit (and so is not tracked). Token counts are None where only requests
    are limited."""
    now = time.time() if now is None else now
    result: dict[str, Any] = {"model": None, "provider": None}
    for scope in _scopes(provider, model):
        result["provider" if scope.prefix.startswith("llm:rl:provider:") else "model"] = await _scope_usage(
            redis_client, scope, now,
        )
    return result


# ---------------------------------------------------------------------------
# Concurrency cap
# ---------------------------------------------------------------------------


async def acquire_slot(
    redis_client: Any, lease_id: str, *, cap: int, lease_seconds: float, now: float | None = None,
) -> bool:
    """Take one of `cap` slots with a lease that expires after lease_seconds. Never blocks."""
    now = time.time() if now is None else now
    async with redis_client.pipeline(transaction=True) as pipe:
        for _ in range(_MAX_TRANSACTION_RETRIES):
            try:
                await pipe.watch(CONCURRENCY_KEY)
                live = await pipe.zcount(CONCURRENCY_KEY, f"({now}", "+inf")
                if live >= cap:
                    await pipe.unwatch()
                    return False
                pipe.multi()
                pipe.zremrangebyscore(CONCURRENCY_KEY, "-inf", now)
                pipe.zadd(CONCURRENCY_KEY, {lease_id: now + lease_seconds})
                pipe.expire(CONCURRENCY_KEY, math.ceil(lease_seconds) * 2)
                await pipe.execute()
            except WatchError:
                continue
            return True
    return False


async def release_slot(redis_client: Any, lease_id: str) -> None:
    await redis_client.zrem(CONCURRENCY_KEY, lease_id)


@asynccontextmanager
async def concurrency_slot(redis_client: Any, *, clock: Callable[[], float] = time.time) -> AsyncIterator[None]:
    """Hold one of LLM_MAX_CONCURRENCY slots for the duration of the block.

    Waits (polling) up to LLM_LIMITER_MAX_WAIT_SECONDS, then raises SlotTimeoutError.
    """
    settings = get_settings()
    lease_id = uuid.uuid4().hex
    lease_seconds = settings.llm_call_timeout_seconds + _LEASE_MARGIN_SECONDS
    deadline = time.monotonic() + settings.llm_limiter_max_wait_seconds
    while not await acquire_slot(
        redis_client, lease_id, cap=settings.llm_max_concurrency, lease_seconds=lease_seconds, now=clock(),
    ):
        if time.monotonic() >= deadline:
            raise SlotTimeoutError(f"No LLM concurrency slot free after {settings.llm_limiter_max_wait_seconds}s")
        await asyncio.sleep(_SLOT_POLL_SECONDS + random.uniform(0, _SLOT_POLL_JITTER_SECONDS))  # noqa: S311 - jitter
    try:
        yield
    finally:
        await release_slot(redis_client, lease_id)

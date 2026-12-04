"""Ordered model chain with failover and per-model cooldowns.

Every call walks the chain from the top, so a recovered primary is used again as soon as its
cooldown ends. Per-model state lives in Redis (shared by all workers) under
``llm:state:{provider}:{model}`` as a hash with fields status, until, consecutive_failures,
last_error_kind, breaker and updated_at; recent transient errors are a sorted set under
``llm:breaker:{provider}:{model}``.

How each failure kind is handled (see LLMErrorKind):
- RATE_LIMIT: cooldown for Retry-After, else LLM_COOLDOWN_DEFAULT_SECONDS; fail over.
- TRANSIENT (circuit breaker): every error is counted, the same-model retry included. At
  LLM_BREAKER_FAILURES errors within LLM_BREAKER_WINDOW_SECONDS the breaker opens: the model cools
  down for LLM_BREAKER_COOLDOWN_SECONDS. Below that, the call retries the same model once after ~1s,
  unless the breaker opened meanwhile (another call or worker), and then fails over. A success resets
  the count. After a breaker cooldown the next call may try the model again (half-open); one more
  transient error reopens the breaker at once.
- MODEL_GONE: unavailable for LLM_UNAVAILABLE_HOURS; fail over.
- AUTH, CONFIG: unavailable for 24 hours; fail over.
- BAD_REQUEST, BAD_OUTPUT, or a failed `validate`: no state change; fail over for this call only.

Before each request the client-side limiter (limiter.py) must grant a rate-limit reservation, and the
call itself holds one of LLM_MAX_CONCURRENCY global slots.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.core.config import LLMRole, get_settings
from app.core.llm_config import get_model_price
from app.llm import limiter
from app.llm.exceptions import AllModelsUnavailableError, BudgetExceededError, LLMCallError, LLMErrorKind
from app.llm.spend_tracker import DEFAULT_DAILY_LIMIT_USD, SpendTracker, estimate_call_cost, is_free
from app.llm.wrapper import _DEFAULT_MAX_TOKENS, _complete

logger = logging.getLogger(__name__)

_STATE_KEY = "llm:state:{provider}:{model}"
_BREAKER_KEY = "llm:breaker:{provider}:{model}"
# Long enough to outlive any cooldown; stops keys for models removed from the chain piling up.
_STATE_TTL_SECONDS = 7 * 86_400
_AUTH_UNAVAILABLE_SECONDS = 24 * 3_600
_TRANSIENT_BACKOFF_SECONDS = 1.0
_TRANSIENT_JITTER_SECONDS = 0.5

# Chain entries already warned about, so a misconfigured entry logs once per process, not once per call.
_warned: set[tuple[str, str, str]] = set()


def _now() -> float:
    return time.time()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# ---------------------------------------------------------------------------
# Chain
# ---------------------------------------------------------------------------


def _warn_once(provider: str, model: str, reason: str, level: int = logging.WARNING) -> None:
    if (provider, model, reason) not in _warned:
        _warned.add((provider, model, reason))
        logger.log(level, "Skipping LLM chain entry %s:%s: %s", provider, model, reason)


def resolve_chain(role: LLMRole = "persona") -> list[tuple[str, str]]:
    """The ordered (provider, model) chain for a role.

    The role override (LLM_MODEL_<ROLE>) if set, else AGENT_PROVIDER/AGENT_MODEL, then
    LLM_FALLBACK_MODELS; de-duplicated. Entries whose model has no price in MODEL_CATALOG (its spend
    could not be capped; logged as ERROR) or whose provider has no API key are skipped.
    """
    settings = get_settings()
    head = settings.model_for_role(role) or (settings.agent_provider, settings.agent_model)
    chain: list[tuple[str, str]] = []
    for provider, model in [head, *settings.fallback_models]:
        if (provider, model) in chain:
            continue
        if get_model_price(model) is None:
            _warn_once(provider, model, "model has no price in MODEL_CATALOG", logging.ERROR)
            continue
        if not settings.api_key_for(provider):
            _warn_once(provider, model, "provider has no API key")
            continue
        chain.append((provider, model))
    return chain


# ---------------------------------------------------------------------------
# Per-model state
# ---------------------------------------------------------------------------


class ModelStatus(StrEnum):
    OK = "ok"
    COOLDOWN = "cooldown"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ModelState:
    status: ModelStatus = ModelStatus.OK
    until: float = 0.0
    consecutive_failures: int = 0
    last_error_kind: str | None = None
    updated_at: float = 0.0
    # True while the current or last cooldown was set by the circuit breaker (cleared by a success).
    breaker: bool = False

    def blocked(self, now: float) -> bool:
        """True while a cooldown or unavailability window is still running."""
        return self.status is not ModelStatus.OK and self.until > now

    def half_open(self, now: float) -> bool:
        """True once a breaker cooldown has ended and no call has succeeded since."""
        return self.breaker and self.status is ModelStatus.COOLDOWN and not self.blocked(now)


def _key(provider: str, model: str) -> str:
    return _STATE_KEY.format(provider=provider, model=model)


def _breaker_key(provider: str, model: str) -> str:
    return _BREAKER_KEY.format(provider=provider, model=model)


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def get_state(redis_client: Any, provider: str, model: str) -> ModelState:
    raw = await redis_client.hgetall(_key(provider, model))
    if not raw:
        return ModelState()
    fields = {_text(k): _text(v) for k, v in raw.items()}
    return ModelState(
        status=ModelStatus(fields.get("status", ModelStatus.OK)),
        until=float(fields.get("until", 0.0)),
        consecutive_failures=int(fields.get("consecutive_failures", 0)),
        last_error_kind=fields.get("last_error_kind") or None,
        updated_at=float(fields.get("updated_at", 0.0)),
        breaker=fields.get("breaker") == "1",
    )


async def _write(redis_client: Any, provider: str, model: str, fields: dict[str, str | float]) -> None:
    key = _key(provider, model)
    await redis_client.hset(key, mapping=fields)
    await redis_client.expire(key, _STATE_TTL_SECONDS)


def _blocked_fields(
    status: ModelStatus, seconds: float, kind: LLMErrorKind, now: float | None, *, breaker: bool = False,
) -> dict[str, Any]:
    now = _now() if now is None else now
    return {
        "status": status.value, "until": now + seconds, "last_error_kind": kind.value,
        "breaker": int(breaker), "updated_at": now,
    }


async def mark_cooldown(  # noqa: PLR0913 - the key needs provider and model
    redis_client: Any, provider: str, model: str, seconds: float, kind: LLMErrorKind, *,
    now: float | None = None, breaker: bool = False,
) -> float:
    """Skip the model for `seconds`. `breaker` marks a circuit-breaker cooldown. Returns the expiry."""
    fields = _blocked_fields(ModelStatus.COOLDOWN, seconds, kind, now, breaker=breaker)
    await _write(redis_client, provider, model, fields)
    return fields["until"]


async def mark_unavailable(  # noqa: PLR0913 - the key needs provider and model
    redis_client: Any, provider: str, model: str, seconds: float, kind: LLMErrorKind, *, now: float | None = None,
) -> float:
    """Skip the model for `seconds` because it is gone or not usable with our credentials. Returns the expiry."""
    fields = _blocked_fields(ModelStatus.UNAVAILABLE, seconds, kind, now)
    await _write(redis_client, provider, model, fields)
    return fields["until"]


async def mark_ok(redis_client: Any, provider: str, model: str, *, now: float | None = None) -> None:
    """Clear any cooldown, the breaker and the failure count. last_error_kind is kept as history."""
    now = _now() if now is None else now
    await redis_client.delete(_breaker_key(provider, model))
    await _write(
        redis_client, provider, model,
        {"status": ModelStatus.OK.value, "until": 0.0, "consecutive_failures": 0, "breaker": 0, "updated_at": now},
    )


async def record_failure(
    redis_client: Any, provider: str, model: str, kind: LLMErrorKind, *, now: float | None = None,
) -> int:
    """Count one transient error. Returns how many fall within LLM_BREAKER_WINDOW_SECONDS, this one
    included. The count is kept in a sorted set updated in one transaction, so it is exact across
    workers; the hash copy (consecutive_failures) is for display only."""
    now = _now() if now is None else now
    window = get_settings().llm_breaker_window_seconds
    key = _breaker_key(provider, model)
    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(key, "-inf", now - window)
        pipe.zadd(key, {f"{now}:{uuid.uuid4().hex}": now})
        pipe.zcard(key)
        pipe.expire(key, math.ceil(window) + 1)
        _, _, count, _ = await pipe.execute()
    await _write(
        redis_client, provider, model,
        {"consecutive_failures": int(count), "last_error_kind": kind.value, "updated_at": now},
    )
    return int(count)


async def recent_failures(redis_client: Any, provider: str, model: str, *, now: float | None = None) -> int:
    """Transient errors within LLM_BREAKER_WINDOW_SECONDS, as of `now`."""
    now = _now() if now is None else now
    window = get_settings().llm_breaker_window_seconds
    return int(await redis_client.zcount(_breaker_key(provider, model), now - window, "+inf"))


# ---------------------------------------------------------------------------
# Failover
# ---------------------------------------------------------------------------


def _passes(validate: Callable[[str], object] | None, content: str, provider: str, model: str) -> bool:
    if validate is None:
        return True
    try:
        return validate(content) is not False
    except Exception as exc:  # noqa: BLE001 - any validator failure means "try the next model"
        logger.warning("Output from %s:%s failed validation: %s", provider, model, type(exc).__name__)
        return False


async def _trip_breaker(redis_client: Any, provider: str, model: str, kind: LLMErrorKind) -> float | None:
    """Count a transient error and open the breaker if due. Returns the expiry if the model is blocked."""
    settings = get_settings()
    now = _now()
    state = await get_state(redis_client, provider, model)
    failures = await record_failure(redis_client, provider, model, kind, now=now)
    cooldown = settings.llm_breaker_cooldown_seconds
    if state.blocked(now):
        # Another call or worker opened it while this request was in flight.
        return state.until
    if state.half_open(now):
        logger.warning(
            "%s:%s failed again after its breaker cooldown; cooling down for %.0fs", provider, model, cooldown,
        )
        return await mark_cooldown(redis_client, provider, model, cooldown, kind, now=now, breaker=True)
    if failures >= settings.llm_breaker_failures:
        logger.warning(
            "%s:%s breaker open: %d transient errors within %.0fs; cooling down for %.0fs",
            provider, model, failures, settings.llm_breaker_window_seconds, cooldown,
        )
        return await mark_cooldown(redis_client, provider, model, cooldown, kind, now=now, breaker=True)
    logger.warning("%s:%s transient error %d of %d", provider, model, failures, settings.llm_breaker_failures)
    return None


async def _handle_failure(redis_client: Any, provider: str, model: str, exc: LLMCallError) -> float | None:
    """Update the model's state for a failed call. Returns the expiry if the model is now blocked."""
    settings = get_settings()
    kind = exc.kind
    if kind is LLMErrorKind.RATE_LIMIT:
        seconds = exc.retry_after_seconds
        if seconds is None:
            seconds = settings.llm_cooldown_default_seconds
        logger.warning("%s:%s rate limited; cooling down for %.0fs", provider, model, seconds)
        return await mark_cooldown(redis_client, provider, model, seconds, kind)
    if kind is LLMErrorKind.TRANSIENT:
        return await _trip_breaker(redis_client, provider, model, kind)
    if kind is LLMErrorKind.MODEL_GONE:
        logger.error(
            "Model %s:%s is gone (%s); skipping it for %.1fh",
            provider, model, exc, settings.llm_unavailable_hours,
        )
        return await mark_unavailable(redis_client, provider, model, settings.llm_unavailable_hours * 3_600, kind)
    if kind in (LLMErrorKind.AUTH, LLMErrorKind.CONFIG):
        logger.error("Model %s:%s is unusable (%s: %s); skipping it for 24h", provider, model, kind, exc)
        return await mark_unavailable(redis_client, provider, model, _AUTH_UNAVAILABLE_SECONDS, kind)
    logger.warning("%s:%s call failed (%s); trying the next model", provider, model, kind)
    return None


@dataclass(frozen=True)
class _Request:
    messages: list[dict[str, str]]
    system: str
    validate: Callable[[str], object] | None
    max_tokens: int
    daily_limit_usd: float
    est_tokens: int


@dataclass
class _Walk:
    """What one pass over the chain saw when no model succeeded."""

    called: bool = False  # at least one request reached a provider
    expiries: list[float] = field(default_factory=list)  # cooldown and unavailability ends (epoch)
    limiter_waits: list[float] = field(default_factory=list)  # seconds, from limiter refusals
    at: float = 0.0

    def shortest_limiter_wait(self) -> float | None:
        finite = [w for w in self.limiter_waits if math.isfinite(w)]
        return min(finite) if finite else None

    def earliest_until(self) -> float | None:
        wait = self.shortest_limiter_wait()
        candidates = [*self.expiries, *([self.at + wait] if wait is not None else [])]
        return min(candidates) if candidates else None


async def complete(  # noqa: PLR0913 - mirrors the wrapper's call options
    redis_client: Any,
    messages: list[dict[str, str]],
    system: str,
    *,
    role: LLMRole = "persona",
    validate: Callable[[str], object] | None = None,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
    daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
) -> dict[str, Any]:
    """Run one completion on the first model in the role's chain that is available and answers well.

    `validate(content)` may raise or return False to reject an answer; the next model is then tried.
    Models the client-side limiter refuses are skipped without waiting. If nothing was called and at
    least one model was skipped by the limiter, waits for the shortest limiter wait (if it is within
    LLM_LIMITER_MAX_WAIT_SECONDS) and walks the chain once more.

    A paid model whose estimated cost would cross the daily or monthly cap is skipped like any
    unavailable model, so at the cap the chain falls through to free models.

    Returns the `_complete` result (content, tokens, cost_usd, model) plus `provider` and `attempts`.
    Raises AllModelsUnavailableError if no model succeeded.
    """
    request = _Request(
        messages=messages,
        system=system,
        validate=validate,
        max_tokens=max_tokens,
        daily_limit_usd=daily_limit_usd,
        est_tokens=limiter.estimate_tokens(system, messages, max_tokens),
    )
    chain = resolve_chain(role)
    attempts: list[dict[str, Any]] = []

    walk = await _walk_chain(redis_client, chain, request, attempts)
    if isinstance(walk, dict):
        return walk
    wait = walk.shortest_limiter_wait()
    if not walk.called and wait is not None and wait <= get_settings().llm_limiter_max_wait_seconds:
        logger.info("Every available LLM model is rate limited; waiting %.1fs", wait)
        await _sleep(wait)
        walk = await _walk_chain(redis_client, chain, request, attempts)
        if isinstance(walk, dict):
            return walk

    raise AllModelsUnavailableError(attempts, walk.earliest_until())


# ---------------------------------------------------------------------------
# Mode
# ---------------------------------------------------------------------------


class LLMMode(StrEnum):
    NORMAL = "normal"  # the first chain model is available
    DEGRADED = "degraded"  # it is not, but another chain model is
    CACHE_ONLY = "cache_only"  # no chain model is available


@dataclass(frozen=True)
class ModeReport:
    mode: LLMMode
    degraded_reason: str | None = None


def _format_utc(ts: float, now: float) -> str:
    when = datetime.fromtimestamp(ts, UTC)
    same_day = when.date() == datetime.fromtimestamp(now, UTC).date()
    return when.strftime("%H:%M UTC" if same_day else "%Y-%m-%d %H:%M UTC")


async def _why_unavailable(redis_client: Any, provider: str, model: str, now: float) -> tuple[str, float | None] | None:
    """(reason, until) if the model cannot be used right now, else None. Rate-limit windows are not
    counted: they clear within seconds and the gateway waits for them."""
    state = await get_state(redis_client, provider, model)
    if state.blocked(now):
        what = "cooling down" if state.status is ModelStatus.COOLDOWN else "unavailable"
        return f"{what} until {_format_utc(state.until, now)} ({state.last_error_kind})", state.until
    if not is_free(model):
        period = await SpendTracker(redis_client).async_over_cap()
        if period is not None:
            return f"over the {period} spend cap", None
    return None


async def get_llm_mode_report(redis_client: Any, role: LLMRole = "persona", now: float | None = None) -> ModeReport:
    """The role's LLM mode with a human-readable reason when it is not NORMAL."""
    now = _now() if now is None else now
    chain = resolve_chain(role)
    if not chain:
        return ModeReport(LLMMode.CACHE_ONLY, "no LLM model is configured (check API keys and LLM_FALLBACK_MODELS)")

    reasons = [await _why_unavailable(redis_client, provider, model, now) for provider, model in chain]
    primary_reason = reasons[0]
    if primary_reason is None:
        return ModeReport(LLMMode.NORMAL)
    provider, model = chain[0]
    if any(r is None for r in reasons[1:]):
        return ModeReport(LLMMode.DEGRADED, f"primary {provider}:{model} {primary_reason[0]}")
    untils = [r[1] for r in reasons if r is not None and r[1] is not None]
    recovery = f"; first expected back at {_format_utc(min(untils), now)}" if untils else ""
    return ModeReport(LLMMode.CACHE_ONLY, f"no LLM model available{recovery}")


async def get_llm_mode(redis_client: Any, role: LLMRole = "persona") -> LLMMode:
    return (await get_llm_mode_report(redis_client, role)).mode


async def _affordable(redis_client: Any, model: str, request: _Request) -> bool:
    """Free models always; a paid model only if its estimated cost fits under both caps right now."""
    if is_free(model):
        return True
    estimate = estimate_call_cost(model, request.system, request.messages, request.max_tokens)
    tracker = SpendTracker(redis_client, daily_limit_usd=request.daily_limit_usd)
    return await tracker.async_can_afford(estimate)


async def _may_retry(redis_client: Any, provider: str, model: str, walk: _Walk) -> bool:
    """Back off before the one same-model retry, then check the breaker again: another call or
    worker may have opened it meanwhile. False (and the expiry recorded) if the model is now blocked."""
    await _sleep(_TRANSIENT_BACKOFF_SECONDS + random.uniform(0, _TRANSIENT_JITTER_SECONDS))  # noqa: S311 - jitter, not crypto
    state = await get_state(redis_client, provider, model)
    if state.blocked(_now()):
        walk.expiries.append(state.until)
        return False
    return True


async def _walk_chain(  # noqa: C901, PLR0912 - one branch per outcome keeps the policy readable
    redis_client: Any, chain: list[tuple[str, str]], request: _Request, attempts: list[dict[str, Any]],
) -> dict[str, Any] | _Walk:
    """One pass over the chain. Returns the successful result dict, or a _Walk summary."""
    walk = _Walk(at=_now())

    def attempt(provider: str, model: str, outcome: str, latency: float = 0.0) -> None:
        attempts.append({"provider": provider, "model": model, "outcome": outcome, "latency_seconds": latency})

    for provider, model in chain:
        state = await get_state(redis_client, provider, model)
        if state.blocked(_now()):
            attempt(provider, model, f"skipped_{state.status.value}")
            walk.expiries.append(state.until)
            continue
        if not await _affordable(redis_client, model, request):
            attempt(provider, model, "skipped_budget")
            continue

        for try_number in (1, 2):
            acquired = await limiter.try_acquire(redis_client, provider, model, request.est_tokens, now=_now())
            if not acquired.ok:
                attempt(provider, model, "skipped_rate_limit")
                walk.limiter_waits.append(acquired.wait_seconds)
                if math.isinf(acquired.wait_seconds):
                    _warn_once(provider, model, f"a {request.est_tokens}-token request exceeds its token limit")
                break

            walk.called = True
            start = time.monotonic()
            try:
                async with limiter.concurrency_slot(redis_client, clock=_now):
                    result = await _complete(
                        model=model,
                        provider=provider,  # type: ignore[arg-type]
                        system=request.system,
                        messages=request.messages,
                        redis_client=redis_client,
                        daily_limit_usd=request.daily_limit_usd,
                        max_tokens=request.max_tokens,
                    )
            except limiter.SlotTimeoutError as exc:
                attempt(provider, model, "concurrency_timeout", time.monotonic() - start)
                raise AllModelsUnavailableError(attempts, None) from exc
            except BudgetExceededError:
                # Another worker took the last of the budget between the check above and the reservation.
                attempt(provider, model, "skipped_budget", time.monotonic() - start)
                break
            except LLMCallError as exc:
                # The token estimate stays recorded: the real count is unknown and over-counting is safe.
                attempt(provider, model, exc.kind.value, time.monotonic() - start)
                until = await _handle_failure(redis_client, provider, model, exc)
                if until is not None:
                    walk.expiries.append(until)
                    break
                if exc.kind is LLMErrorKind.TRANSIENT and try_number == 1 and await _may_retry(
                    redis_client, provider, model, walk,
                ):
                    continue
                break

            await limiter.record_usage(
                redis_client, provider, model, result["input_tokens"] + result["output_tokens"],
                reservation=acquired.reservation,
            )
            if not _passes(request.validate, result["content"], provider, model):
                attempt(provider, model, "invalid_output", time.monotonic() - start)
                break

            attempt(provider, model, "ok", time.monotonic() - start)
            await mark_ok(redis_client, provider, model)
            if len(attempts) > 1:
                logger.info("LLM call served by %s:%s after %d attempts", provider, model, len(attempts))
            return {**result, "provider": provider, "attempts": attempts}

    return walk

"""LLM-related exceptions for the HedgeFund V2 agent system."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any

import openai


class BudgetExceededError(Exception):
    """Raised when a call's estimated cost would take spend over the daily or monthly cap.

    Attributes:
        current_spend_usd: Spend in the period before this call.
        limit_usd: The cap for that period.
        projected_cost_usd: The estimated cost of the call that was refused.
        period: "daily" or "monthly".
    """

    def __init__(
        self,
        current_spend_usd: float,
        limit_usd: float,
        projected_cost_usd: float,
        period: str = "daily",
    ) -> None:
        self.current_spend_usd = current_spend_usd
        self.limit_usd = limit_usd
        self.projected_cost_usd = projected_cost_usd
        self.period = period
        super().__init__(
            f"{period.capitalize()} LLM budget exceeded: current=${current_spend_usd:.4f}, "
            f"limit=${limit_usd:.4f}, projected call cost=${projected_cost_usd:.4f}"
        )


class LLMErrorKind(StrEnum):
    """Why an LLM call failed, coarse enough to decide retry, cooldown or failover."""

    RATE_LIMIT = "rate_limit"  # 429
    TRANSIENT = "transient"  # 5xx, 408, timeout, connection failure
    MODEL_GONE = "model_gone"  # 404, 410, or a 400 saying the model is unknown
    AUTH = "auth"  # 401, 403
    BAD_REQUEST = "bad_request"  # any other 4xx, for example a request that is too large
    BAD_OUTPUT = "bad_output"  # empty or unparsable content
    CONFIG = "config"  # missing API key or unknown provider


class LLMCallError(Exception):
    """Raised when an LLM API call fails for a non-budget reason.

    Wraps underlying API errors (network failures, model errors, timeouts)
    to provide a consistent error surface throughout the application.

    Attributes:
        kind: The failure class, see LLMErrorKind.
        retry_after_seconds: The provider's Retry-After on a 429 or 503, if it sent one.
        original_error: The underlying exception that caused the failure.
        model: The model that was being called.
    """

    def __init__(
        self,
        message: str,
        model: str = "",
        original_error: Exception | None = None,
        *,
        kind: LLMErrorKind,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.model = model
        self.original_error = original_error
        self.kind = kind
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class UnknownModelError(LLMCallError):
    """Raised before any request for a model with no price in MODEL_CATALOG.

    Spend on an unpriced model could not be counted against the caps, so such calls fail closed.
    """

    def __init__(self, model: str) -> None:
        super().__init__(
            f"Model {model!r} has no price in MODEL_CATALOG (app/core/llm_config.py); refusing to call it",
            model=model,
            kind=LLMErrorKind.CONFIG,
        )


class AllModelsUnavailableError(Exception):
    """Raised by the gateway when every model in the chain failed or was skipped.

    Attributes:
        attempts: One dict per model tried or skipped: provider, model, outcome, latency_seconds.
        earliest_until: Epoch seconds at which the first cooling-down or unavailable model frees up,
            or None if no model is in cooldown (they all failed for per-call reasons).
    """

    def __init__(self, attempts: list[dict[str, Any]], earliest_until: float | None) -> None:
        self.attempts = attempts
        self.earliest_until = earliest_until
        outcomes = ", ".join(f"{a['provider']}:{a['model']}={a['outcome']}" for a in attempts) or "empty chain"
        super().__init__(f"All LLM models unavailable ({outcomes})")


# Providers word "this model does not exist" differently and some return it as a 400. These patterns are
# deliberately narrow: a false MODEL_GONE takes a working model out of the chain, a false BAD_REQUEST does not.
_MODEL_GONE_CODES = frozenset({"model_not_found", "model_decommissioned"})
_MODEL_GONE_MESSAGE = re.compile(
    r"\b(unknown|invalid|unsupported)\s+model\b"
    r"|\bmodels?\b.{0,120}?\b(not found|does not exist|decommissioned|no longer (available|supported))\b",
    re.IGNORECASE | re.DOTALL,
)


def _says_model_is_unknown(exc: openai.APIStatusError) -> bool:
    return exc.code in _MODEL_GONE_CODES or bool(_MODEL_GONE_MESSAGE.search(exc.message))


def _retry_after_seconds(exc: openai.APIStatusError) -> float | None:
    """Retry-After as seconds (RFC 9110 allows delta-seconds or an HTTP date); None if absent or unparsable."""
    raw = exc.response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(float(raw), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def _kind_for_status(exc: openai.APIStatusError) -> LLMErrorKind:
    status = exc.status_code
    if status == 429:
        return LLMErrorKind.RATE_LIMIT
    if status in (401, 403):
        return LLMErrorKind.AUTH
    if status in (404, 410):
        return LLMErrorKind.MODEL_GONE
    if status == 408 or status >= 500:
        return LLMErrorKind.TRANSIENT
    if status == 400 and _says_model_is_unknown(exc):
        return LLMErrorKind.MODEL_GONE
    return LLMErrorKind.BAD_REQUEST


def classify_exception(exc: Exception, *, model: str = "", provider: str = "") -> LLMCallError:
    """Map an exception raised by an OpenAI-compatible SDK call to an LLMCallError with a kind.

    An LLMCallError is returned unchanged. Exceptions that do not come from the SDK's HTTP layer are
    classified BAD_REQUEST: they say nothing about whether the model is available.
    """
    if isinstance(exc, LLMCallError):
        return exc

    retry_after: float | None = None
    if isinstance(exc, openai.APIConnectionError):  # includes APITimeoutError
        kind = LLMErrorKind.TRANSIENT
    elif isinstance(exc, openai.APIStatusError):
        kind = _kind_for_status(exc)
        if exc.status_code in (429, 503):
            retry_after = _retry_after_seconds(exc)
    elif isinstance(exc, openai.APIResponseValidationError):
        kind = LLMErrorKind.BAD_OUTPUT
    else:
        kind = LLMErrorKind.BAD_REQUEST

    return LLMCallError(
        f"{provider} API error ({kind}) during {model} call: {type(exc).__name__}: {exc}",
        model=model,
        original_error=exc,
        kind=kind,
        retry_after_seconds=retry_after,
    )

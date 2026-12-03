"""LLM model catalog: per-model prices and capabilities, kept as data.

Prices are USD per 1M tokens. Any capability, tier, or data-use fact that has not
been verified against provider documentation is None or "unknown"; fill it in
only from a verified source, never from memory.

This module must not import from the rest of the app package.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Provider = Literal["deepseek", "openrouter", "nvidia", "google", "groq"]
Tier = Literal["premium", "standard", "free"]
DataUse = Literal["may_train", "no_training", "unknown"]


@dataclass(frozen=True, kw_only=True)
class ModelPrice:
    # None: the provider's cache-hit rate has not been recorded.
    input_cache_hit: float | None = None
    input_cache_miss: float
    output: float
    # Optional second rate set for providers that bill peak and off-peak differently.
    input_cache_miss_off_peak: float | None = None
    output_off_peak: float | None = None


@dataclass(frozen=True, kw_only=True)
class RateLimits:
    """Provider-side quota for one model. None means no limit is recorded, not unlimited."""

    rpm: int | None = None  # requests per minute
    rpd: int | None = None  # requests per day
    tpm: int | None = None  # tokens per minute
    tpd: int | None = None  # tokens per day


@dataclass(frozen=True, kw_only=True)
class ModelSpec:
    id: str
    # None: not served by a configured provider (no route in llm/wrapper.py).
    provider: Provider | None
    # None: not yet assigned; tiers are chosen from eval results (Phase 14).
    tier: Tier | None
    price: ModelPrice | None
    supports_tool_calling: bool | None = None
    supports_json_mode: bool | None = None
    context_window: int | None = None
    data_use: DataUse = "unknown"
    rate_limits: RateLimits | None = None
    retired: bool = False
    note: str | None = None
    # Extra keyword arguments merged into every chat.completions.create call for this model.
    default_params: dict[str, Any] | None = None


_MODELS: tuple[ModelSpec, ...] = (
    # Zero-cost OpenRouter variants. Listed explicitly rather than left to the
    # unpriced fallback so they resolve to a real $0.00 instead of a warning.
    # These are rate limited per account, not per model - see the free tier
    # request caps in OpenRouter's rate limit docs.
    ModelSpec(
        id="nvidia/nemotron-3-super-120b-a12b:free",
        provider="openrouter",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        retired=True,
        note="OpenRouter returns 404 'unavailable for free' (December 2026).",
    ),
    ModelSpec(
        id="dots-studio/dots-3-note-preview:free",
        provider="openrouter",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
    ),
    ModelSpec(
        id="inclusionai/ling-3.0-flash-fin:free",
        provider="openrouter",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
    ),
    ModelSpec(
        id="deepseek/deepseek-v4-flash-0731:free",
        provider="openrouter",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
    ),
    # Paid equivalent of the Ling free model above, if the free caps become limiting
    ModelSpec(
        id="inclusionai/ling-3.0-flash-fin",
        provider="openrouter",
        tier=None,
        price=ModelPrice(input_cache_miss=0.06, output=0.18),
    ),
    # DeepSeek — api-docs.deepseek.com/quick_start/pricing
    # DeepSeek bills different rates at peak and off-peak hours; the peak rate is
    # recorded in the main fields so the daily ceiling is never under-counted.
    ModelSpec(
        id="deepseek-flash",
        provider="deepseek",
        tier=None,
        price=ModelPrice(input_cache_miss=0.30, output=1.20),
    ),
    ModelSpec(
        id="deepseek-v4-pro",
        provider="deepseek",
        tier=None,
        price=ModelPrice(input_cache_miss=1.32, output=3.96),
    ),
    # OpenRouter — openrouter.ai/qwen/qwen3.6-plus
    ModelSpec(
        id="qwen/qwen3.6-plus",
        provider="openrouter",
        tier=None,
        price=ModelPrice(input_cache_miss=0.325, output=1.95),
    ),
    ModelSpec(
        id="qwen/qwen3.6-plus-preview",
        provider="openrouter",
        tier=None,
        price=ModelPrice(input_cache_miss=0.325, output=1.95),
    ),
    # OpenAI. Priced for cost accounting only; there is no OpenAI provider route.
    ModelSpec(
        id="gpt-4o",
        provider=None,
        tier=None,
        price=ModelPrice(input_cache_miss=2.50, output=10.00),
    ),
    ModelSpec(
        id="gpt-4o-mini",
        provider=None,
        tier=None,
        price=ModelPrice(input_cache_miss=0.15, output=0.60),
    ),
    ModelSpec(
        id="deepseek-ai/deepseek-v4.1-flash",
        provider="nvidia",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        rate_limits=RateLimits(rpm=40),
        retired=True,
        note="NVIDIA returned 410 Gone (December 2026).",
    ),
    # Current provider chain (PROJECT_CONTEXT.md section 12), primary first.
    # Limits are free-tier quotas from the owner's provider dashboards (December 2026);
    # providers change them without notice, so re-check before relying on them.
    # default_params follow NVIDIA's own request samples for each model.
    ModelSpec(
        id="moonshotai/kimi-k3.1-pro",
        provider="nvidia",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        rate_limits=RateLimits(rpm=40),
        note="NVIDIA free trial endpoint; no token limit recorded.",
        default_params={"reasoning_effort": "low"},
    ),
    ModelSpec(
        id="nvidia/nemotron-3.5-super-vl-120b-a12b",
        provider="nvidia",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        rate_limits=RateLimits(rpm=40),
        note="NVIDIA free trial endpoint; no token limit recorded.",
        default_params={"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}},
    ),
    ModelSpec(
        id="minimaxai/minimax-m3.1-flash",
        provider="nvidia",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        rate_limits=RateLimits(rpm=40),
        note="NVIDIA free trial endpoint; no token limit recorded.",
    ),
    # Google unpaid-quota terms: content may be used to improve Google products.
    ModelSpec(
        id="gemini-4-hydrogen",
        provider="google",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        data_use="may_train",
        rate_limits=RateLimits(rpm=5, rpd=20, tpm=250_000),
    ),
    ModelSpec(
        id="gemini-3.8-flash",
        provider="google",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        data_use="may_train",
        rate_limits=RateLimits(rpm=5, rpd=20, tpm=250_000),
    ),
    ModelSpec(
        id="gemini-3.5-flash-lite",
        provider="google",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        data_use="may_train",
        rate_limits=RateLimits(rpm=15, rpd=500, tpm=250_000),
    ),
    ModelSpec(
        id="qwen/qwen3.8-27b",
        provider="groq",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        rate_limits=RateLimits(rpm=30, rpd=1_000, tpm=8_000, tpd=200_000),
    ),
    ModelSpec(
        id="openai/gpt-oss-120b",
        provider="groq",
        tier="free",
        price=ModelPrice(input_cache_miss=0.0, output=0.0),
        rate_limits=RateLimits(rpm=30, rpd=1_000, tpm=8_000, tpd=200_000),
    ),
)

MODEL_CATALOG: dict[str, ModelSpec] = {m.id: m for m in _MODELS}


def get_model_price(model_id: str) -> ModelPrice | None:
    """Return the catalog price for *model_id*, or None if it is not priced."""
    spec = MODEL_CATALOG.get(model_id)
    return spec.price if spec is not None else None

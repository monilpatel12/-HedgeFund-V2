"""LLM call wrapper with Redis-backed cost gate and multi-provider routing.

ALL LLM calls MUST go through this wrapper.

Supports multiple OpenAI-compatible LLM providers:
- NVIDIA: base_url=https://integrate.api.nvidia.com/v1, key from NVIDIA_API_KEY
- Google: base_url=https://generativelanguage.googleapis.com/v1beta/openai/, key from GEMINI_API_KEY
- DeepSeek: base_url=https://api.deepseek.com, key from DEEPSEEK_API_KEY
- OpenRouter: base_url=https://openrouter.ai/api/v1, key from OPENROUTER_API_KEY

The default provider and model come from AGENT_PROVIDER and AGENT_MODEL
(default nvidia, moonshotai/kimi-k3.1-pro); see PROJECT_CONTEXT.md section 12.6.
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Literal

from openai import AsyncOpenAI

from app.agents.loader import PersonaLoader
from app.agents.partitioner import DataPartitioner
from app.agents.schemas import AgentVerdict
from app.core.config import get_settings
from app.core.llm_config import MODEL_CATALOG
from app.llm.exceptions import LLMCallError, LLMErrorKind, classify_exception
from app.llm.spend_tracker import (
    DEFAULT_DAILY_LIMIT_USD,
    SpendTracker,
    calculate_call_cost,
    estimate_call_cost,
)

logger = logging.getLogger(__name__)


def _make_strict_schema(schema: dict) -> dict:
    """Recursively add additionalProperties: false to all object-type nodes.

    OpenAI strict mode requires this at every level.
    """
    schema = dict(schema)  # shallow copy
    if schema.get("type") == "object":
        schema["additionalProperties"] = False
    if "properties" in schema:
        schema["properties"] = {
            k: _make_strict_schema(v) for k, v in schema["properties"].items()
        }
    if "items" in schema and isinstance(schema["items"], dict):
        schema["items"] = _make_strict_schema(schema["items"])
    if "$defs" in schema:
        schema["$defs"] = {
            k: _make_strict_schema(v) for k, v in schema["$defs"].items()
        }
    return schema


# ---------------------------------------------------------------------------
# Provider configuration
# ---------------------------------------------------------------------------

ProviderType = Literal["deepseek", "openrouter", "nvidia", "google"]

# Reads the same environment overrides as app/tasks/analyse_opportunity.py so
# the two cannot drift apart when a free model slug is retired.
DEFAULT_MODEL = get_settings().agent_model
DEFAULT_PROVIDER: ProviderType = get_settings().agent_provider

# Provider API configurations
PROVIDER_CONFIG: dict[str, dict[str, str]] = {
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
    },
    "nvidia": {
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key_env": "NVIDIA_API_KEY",
    },
    "google": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "api_key_env": "GEMINI_API_KEY",
    },
}


def _get_client(provider: ProviderType, model: str = "") -> AsyncOpenAI:
    """Create an AsyncOpenAI client configured for the specified provider.

    The caller owns the client and must close it.
    """
    config = PROVIDER_CONFIG.get(provider)
    if not config:
        raise LLMCallError(f"Unknown provider: {provider}", model=model, kind=LLMErrorKind.CONFIG)

    api_key = get_settings().api_key_for(provider)
    if not api_key:
        raise LLMCallError(
            f"API key not configured for provider {provider}: {config['api_key_env']} not set",
            model=model,
            kind=LLMErrorKind.CONFIG,
        )

    # SDK retries would stack with task-level retries and spend free-tier quota.
    return AsyncOpenAI(
        base_url=config["base_url"],
        api_key=api_key,
        max_retries=0,
    )


# Request fields the wrapper owns; a catalog default_params entry must never replace them.
_RESERVED_REQUEST_KEYS = frozenset({"model", "messages", "max_tokens", "timeout"})


def _model_default_params(model: str) -> dict[str, Any]:
    """Per-model request parameters from MODEL_CATALOG (empty if none).

    Deep-copied so neither the caller nor the SDK can mutate the shared catalog entry.
    """
    spec = MODEL_CATALOG.get(model)
    if not spec or not spec.default_params:
        return {}
    params = copy.deepcopy(spec.default_params)
    ignored = sorted(_RESERVED_REQUEST_KEYS & params.keys())
    if ignored:
        logger.warning("Ignoring reserved default_params keys %s for model %s", ignored, model)
        for key in ignored:
            del params[key]
    return params

# Reasoning models emit their thinking trace against the same output budget as
# the answer, so a tight ceiling can exhaust the budget before any JSON is
# produced and surface as a parse failure rather than a truncation. The cohen
# prompt was observed truncating mid-JSON at 4096; Ling allows 32768 output
# tokens, so there is headroom to spare here.
_DEFAULT_MAX_TOKENS = 8192


async def _complete(
    *,
    model: str,
    provider: ProviderType,
    system: str,
    messages: list[dict[str, str]],
    redis_client: Any,
    daily_limit_usd: float,
    max_tokens: int,
) -> dict[str, Any]:
    """One chat completion through the spend gate.

    Returns content, input_tokens, output_tokens, cost_usd and model. Before any request, raises
    UnknownModelError for an unpriced model and BudgetExceededError if the estimated cost would cross
    the daily or monthly cap (free models are never refused). Raises LLMCallError (with a kind) for
    every other failure.
    """
    estimate_usd = estimate_call_cost(model, system, messages, max_tokens)
    tracker = SpendTracker(redis_client, daily_limit_usd=daily_limit_usd)

    # One client per call: Celery tasks run each call under its own asyncio.run event loop, and a client
    # bound to a closed loop cannot be reused.
    client = _get_client(provider, model)
    try:
        reservation = await tracker.async_reserve(estimate_usd)
        logger.info("Making LLM call: model=%s, provider=%s, reserved=$%.6f", model, provider, estimate_usd)
        try:
            response = await client.chat.completions.create(
                **_model_default_params(model),
                model=model,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    *messages,
                ],
                timeout=get_settings().llm_call_timeout_seconds,
            )
        except Exception as exc:
            # A refused or failed request is not billed; release the estimate.
            await tracker.async_settle(reservation, 0.0)
            raise classify_exception(exc, model=model, provider=provider) from exc
    finally:
        await client.close()

    # Extract usage and calculate cost
    usage = response.usage
    input_tokens = usage.prompt_tokens if usage else 0
    output_tokens = usage.completion_tokens if usage else 0
    cost_usd = calculate_call_cost(model, input_tokens, output_tokens)

    await tracker.async_settle(reservation, cost_usd)

    logger.info(
        "LLM call complete: model=%s, tokens=%d/%d, cost=$%.6f",
        model, input_tokens, output_tokens, cost_usd,
    )

    if not response.choices:
        raise LLMCallError(
            f"{provider} returned no choices for {model}",
            model=model,
            kind=LLMErrorKind.BAD_OUTPUT,
        )

    return {
        "content": response.choices[0].message.content or "",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
        "model": model,
    }


async def llm_call(
    model: str,
    messages: list[dict[str, str]],
    system: str,
    redis_client: Any,
    provider: ProviderType = DEFAULT_PROVIDER,
    daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
) -> dict[str, Any]:
    """Make a single LLM call to exactly this provider and model, through the cost gate.

    No failover and no cooldown state: scripts/check_models.py relies on this to test one model.
    """
    return await _complete(
        model=model,
        provider=provider,
        system=system,
        messages=messages,
        redis_client=redis_client,
        daily_limit_usd=daily_limit_usd,
        max_tokens=max_tokens,
    )


async def llm_call_with_persona_parsed(
    persona_name: str,
    data_context: dict[str, Any],
    redis_client: Any,
    provider: ProviderType = DEFAULT_PROVIDER,
    model: str = DEFAULT_MODEL,
    daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
) -> AgentVerdict:
    """Call the persona chain with structured JSON output, return validated AgentVerdict.

    The model comes from resolve_chain("persona") with failover (app/llm/gateway.py); `provider`
    and `model` are accepted for compatibility but not used. An answer that does not parse as an
    AgentVerdict counts as a failure and the next model is tried. Raises AllModelsUnavailableError
    when no model produced a valid verdict.
    """
    from app.llm.gateway import complete  # gateway imports this module

    logger.info("[AGENT ROUTING] persona=%s role=persona", persona_name)

    # Partition data and render persona prompt
    partitioner = DataPartitioner()
    loader = PersonaLoader()
    partitioned = partitioner.partition_raw(persona_name, data_context)
    system_prompt = loader.render_persona(persona_name, partitioned)

    # Not all providers support structured output / json_schema mode, so JSON is requested in the
    # prompt and parsed here.
    result = await complete(
        redis_client,
        messages=[
            {
                "role": "user",
                "content": (
                    "Analyse the data in your system prompt and return your verdict "
                    "as a JSON object following your output format exactly. "
                    "Return ONLY the JSON object, no other text."
                ),
            },
        ],
        system=system_prompt,
        role="persona",
        validate=lambda content: _parse_verdict(content, persona_name),
        max_tokens=max_tokens,
        daily_limit_usd=daily_limit_usd,
    )

    # One line per persona naming the model that served it; the persona calls run in parallel, so
    # the per-call lines cannot be matched to a persona by order.
    logger.info(
        "[AGENT ROUTING] persona=%s served by %s:%s attempts=%d tokens=%d/%d",
        persona_name,
        result["provider"],
        result["model"],
        len(result["attempts"]),
        result["input_tokens"],
        result["output_tokens"],
    )

    raw_content = result["content"]
    try:
        return _parse_verdict(raw_content, persona_name)
    except Exception as exc:
        raise LLMCallError(
            f"Failed to parse structured output for {persona_name}: {raw_content[:200]}",
            model=result["model"],
            original_error=exc,
            kind=LLMErrorKind.BAD_OUTPUT,
        ) from exc


def _parse_verdict(raw_content: str, persona_name: str) -> AgentVerdict:
    """Parse model output into an AgentVerdict. Raises on invalid JSON or a schema violation."""
    # Try to extract JSON from the response (handle markdown code blocks)
    json_content = (raw_content or "{}").strip()
    if json_content.startswith("```json"):
        json_content = json_content[7:]
    if json_content.startswith("```"):
        json_content = json_content[3:]
    if json_content.endswith("```"):
        json_content = json_content[:-3]
    json_content = json_content.strip()

    parsed = json.loads(json_content)
    # Ensure persona is set correctly
    parsed["persona"] = persona_name
    return AgentVerdict(**parsed)

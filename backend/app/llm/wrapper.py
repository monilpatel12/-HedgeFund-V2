"""LLM call wrapper with Redis-backed cost gate and multi-provider routing.

ALL LLM calls MUST go through this wrapper.

Supports multiple OpenAI-compatible LLM providers:
- NVIDIA: base_url=https://integrate.api.nvidia.com/v1, key from NVIDIA_API_KEY
- Google: base_url=https://generativelanguage.googleapis.com/v1beta/openai/, key from GEMINI_API_KEY
- Groq: base_url=https://api.groq.com/openai/v1, key from GROQ_API_KEY
- DeepSeek: base_url=https://api.deepseek.com, key from DEEPSEEK_API_KEY
- OpenRouter: base_url=https://openrouter.ai/api/v1, key from OPENROUTER_API_KEY

The default provider and model come from AGENT_PROVIDER and AGENT_MODEL
(default nvidia, moonshotai/kimi-k3.1-pro); see PROJECT_CONTEXT.md section 12.6.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from openai import AsyncOpenAI

from app.agents.loader import PersonaLoader
from app.agents.partitioner import DataPartitioner
from app.agents.schemas import AgentVerdict
from app.core.config import get_settings
from app.core.llm_config import MODEL_CATALOG
from app.llm.exceptions import BudgetExceededError, LLMCallError
from app.llm.spend_tracker import (
    DEFAULT_DAILY_LIMIT_USD,
    SpendTracker,
    calculate_call_cost,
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

ProviderType = Literal["deepseek", "openrouter", "nvidia", "google", "groq"]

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
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "api_key_env": "GROQ_API_KEY",
    },
}


def _get_client(provider: ProviderType) -> AsyncOpenAI:
    """Create an AsyncOpenAI client configured for the specified provider."""
    config = PROVIDER_CONFIG.get(provider)
    if not config:
        raise ValueError(f"Unknown provider: {provider}")
    
    api_key = get_settings().api_key_for(provider)
    if not api_key:
        raise LLMCallError(
            f"API key not configured for provider {provider}: {config['api_key_env']} not set",
            model="",
            original_error=None,
        )
    
    # SDK retries would stack with task-level retries and spend free-tier quota.
    return AsyncOpenAI(
        base_url=config["base_url"],
        api_key=api_key,
        max_retries=0,
    )


def _model_default_params(model: str) -> dict[str, Any]:
    """Per-model request parameters from MODEL_CATALOG (empty if none)."""
    spec = MODEL_CATALOG.get(model)
    return dict(spec.default_params) if spec and spec.default_params else {}


# Conservative per-call cost estimate for pre-flight budget check
_PREFLIGHT_ESTIMATE_USD = 0.005

# Reasoning models emit their thinking trace against the same output budget as
# the answer, so a tight ceiling can exhaust the budget before any JSON is
# produced and surface as a parse failure rather than a truncation. The cohen
# prompt was observed truncating mid-JSON at 4096; Ling allows 32768 output
# tokens, so there is headroom to spare here.
_DEFAULT_MAX_TOKENS = 8192


async def llm_call(
    model: str,
    messages: list[dict[str, str]],
    system: str,
    redis_client: Any,
    provider: ProviderType = DEFAULT_PROVIDER,
    daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
) -> dict[str, Any]:
    """Make a single LLM call through the cost gate with provider routing."""
    tracker = SpendTracker(redis_client, daily_limit_usd=daily_limit_usd)

    # Pre-flight budget check
    within_budget, remaining = await tracker.async_check_budget(_PREFLIGHT_ESTIMATE_USD)
    if not within_budget:
        current = await tracker.async_get_current_spend()
        raise BudgetExceededError(
            current_spend_usd=current,
            limit_usd=daily_limit_usd,
            projected_cost_usd=_PREFLIGHT_ESTIMATE_USD,
        )

    logger.info("Making LLM call: model=%s, provider=%s, remaining_budget=$%.4f", model, provider, remaining)

    try:
        client = _get_client(provider)
        response = await client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[
                {"role": "system", "content": system},
                *messages,
            ],
            **_model_default_params(model),
        )
    except Exception as exc:
        raise LLMCallError(
            f"{provider} API error during {model} call: {exc}",
            model=model,
            original_error=exc,
        ) from exc

    # Extract usage and calculate cost
    usage = response.usage
    input_tokens = usage.prompt_tokens if usage else 0
    output_tokens = usage.completion_tokens if usage else 0
    cost_usd = calculate_call_cost(model, input_tokens, output_tokens)

    await tracker.async_record_spend(cost_usd)

    content = ""
    if response.choices:
        content = response.choices[0].message.content or ""

    logger.info(
        "LLM call complete: model=%s, tokens=%d/%d, cost=$%.6f",
        model, input_tokens, output_tokens, cost_usd,
    )

    return {
        "content": content,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
        "model": model,
    }


async def llm_call_with_persona(
    persona_name: str,
    data_context: dict[str, Any],
    redis_client: Any,
    provider: ProviderType = DEFAULT_PROVIDER,
    model: str = DEFAULT_MODEL,
    daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
) -> dict[str, Any]:
    """Render persona prompt and call LLM with cost gate and provider routing."""
    # Log agent routing at the START of every call
    logger.info("[AGENT ROUTING] persona=%s model=%s provider=%s", persona_name, model, provider)
    
    partitioner = DataPartitioner()
    loader = PersonaLoader()

    partitioned = partitioner.partition_raw(persona_name, data_context)
    system_prompt = loader.render_persona(persona_name, partitioned)

    messages = [
        {
            "role": "user",
            "content": (
                "Analyse the data in your system prompt and return your "
                "verdict as a JSON object following your output format exactly."
            ),
        }
    ]

    result = await llm_call(
        model=model,
        messages=messages,
        system=system_prompt,
        redis_client=redis_client,
        provider=provider,
        daily_limit_usd=daily_limit_usd,
        max_tokens=max_tokens,
    )
    result["persona"] = persona_name
    return result


async def llm_call_with_persona_parsed(
    persona_name: str,
    data_context: dict[str, Any],
    redis_client: Any,
    provider: ProviderType = DEFAULT_PROVIDER,
    model: str = DEFAULT_MODEL,
    daily_limit_usd: float = DEFAULT_DAILY_LIMIT_USD,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
) -> AgentVerdict:
    """Call LLM with structured JSON output, return validated AgentVerdict.
    
    Supports multi-provider routing via provider parameter.
    """
    # Log agent routing at the START of every call
    logger.info("[AGENT ROUTING] persona=%s model=%s provider=%s", persona_name, model, provider)
    
    tracker = SpendTracker(redis_client, daily_limit_usd=daily_limit_usd)

    # Pre-flight budget check
    within_budget, remaining = await tracker.async_check_budget(_PREFLIGHT_ESTIMATE_USD)
    if not within_budget:
        current = await tracker.async_get_current_spend()
        raise BudgetExceededError(
            current_spend_usd=current,
            limit_usd=daily_limit_usd,
            projected_cost_usd=_PREFLIGHT_ESTIMATE_USD,
        )

    logger.info(
        "Making parsed LLM call: persona=%s, model=%s, provider=%s, remaining_budget=$%.4f",
        persona_name, model, provider, remaining,
    )

    # Partition data and render persona prompt
    partitioner = DataPartitioner()
    loader = PersonaLoader()
    partitioned = partitioner.partition_raw(persona_name, data_context)
    system_prompt = loader.render_persona(persona_name, partitioned)

    # Prepare messages
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                "Analyse the data in your system prompt and return your verdict "
                "as a JSON object following your output format exactly. "
                "Return ONLY the JSON object, no other text."
            ),
        },
    ]

    try:
        client = _get_client(provider)
        
        # Note: Not all providers support structured output / json_schema mode
        # For broader compatibility, we request JSON in the prompt and parse manually
        response = await client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=messages,
            **_model_default_params(model),
        )
    except Exception as exc:
        raise LLMCallError(
            f"{provider} API error during {model} parsed call for {persona_name}: {exc}",
            model=model,
            original_error=exc,
        ) from exc

    # Extract usage and calculate cost
    usage = response.usage
    input_tokens = usage.prompt_tokens if usage else 0
    output_tokens = usage.completion_tokens if usage else 0
    cost_usd = calculate_call_cost(model, input_tokens, output_tokens)

    await tracker.async_record_spend(cost_usd)

    logger.info(
        "Parsed LLM call complete: persona=%s, model=%s, provider=%s, tokens=%d/%d, cost=$%.6f",
        persona_name, model, provider, input_tokens, output_tokens, cost_usd,
    )

    # Parse the JSON response into AgentVerdict
    raw_content = response.choices[0].message.content or "{}"
    
    # Try to extract JSON from the response (handle markdown code blocks)
    json_content = raw_content.strip()
    if json_content.startswith("```json"):
        json_content = json_content[7:]
    if json_content.startswith("```"):
        json_content = json_content[3:]
    if json_content.endswith("```"):
        json_content = json_content[:-3]
    json_content = json_content.strip()
    
    try:
        parsed = json.loads(json_content)
        # Ensure persona is set correctly
        parsed["persona"] = persona_name
        verdict = AgentVerdict(**parsed)
    except Exception as exc:
        raise LLMCallError(
            f"Failed to parse structured output for {persona_name}: {raw_content[:200]}",
            model=model,
            original_error=exc,
        ) from exc

    return verdict

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, get_args

import fakeredis
import pytest
from openai import AsyncOpenAI

from app.core.config import ProviderType, get_settings
from app.core.llm_config import MODEL_CATALOG
from app.llm import spend_tracker, wrapper
from app.llm.exceptions import BudgetExceededError, LLMCallError
from tests.factories import make_verdict

SPEND_KEY = "llm:spend:2026-12-02"
KIMI = "moonshotai/kimi-k3.1-pro"
NEMOTRON = "nvidia/nemotron-3.5-super-vl-120b-a12b"
PRICED = "deepseek-flash"  # $0.30 / 1M input, $1.20 / 1M output

KEY_ENV = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "google": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
}


def _response(content: str | None = "hello", prompt_tokens: int = 1_000, completion_tokens: int = 500):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


@dataclass
class FakeOpenAI:
    """Stands in for openai.AsyncOpenAI: records constructor and create() kwargs, never touches the network."""

    response: Any = field(default_factory=_response)
    error: Exception | None = None
    clients: list[dict[str, Any]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, **client_kwargs: Any) -> SimpleNamespace:
        self.clients.append(client_kwargs)
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self._create)))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


@pytest.fixture
def fake_openai(monkeypatch: pytest.MonkeyPatch) -> FakeOpenAI:
    fake = FakeOpenAI()
    monkeypatch.setattr(wrapper, "AsyncOpenAI", fake)
    return fake


@pytest.fixture
def api_keys(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    keys = {provider: f"test-key-{provider}" for provider in KEY_ENV}
    for provider, env_name in KEY_ENV.items():
        monkeypatch.setenv(env_name, keys[provider])
    get_settings.cache_clear()
    return keys


@pytest.fixture
def redis_async(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeAsyncRedis:
    monkeypatch.setattr(spend_tracker, "_today_key", lambda: SPEND_KEY)
    return fakeredis.FakeAsyncRedis()


async def _spent(redis: fakeredis.FakeAsyncRedis) -> float | None:
    raw = await redis.get(SPEND_KEY)
    return None if raw is None else float(raw)


async def _call(redis, model: str = PRICED, provider: str = "deepseek", **kwargs: Any) -> dict[str, Any]:
    return await wrapper.llm_call(
        model=model,
        messages=[{"role": "user", "content": "question"}],
        system="system prompt",
        redis_client=redis,
        provider=provider,  # type: ignore[arg-type]
        **kwargs,
    )


# --- Provider config ---


def test_every_provider_has_a_route() -> None:
    assert set(wrapper.PROVIDER_CONFIG) == set(get_args(ProviderType))
    assert get_args(wrapper.ProviderType) == get_args(ProviderType)


@pytest.mark.parametrize(
    ("provider", "base_url"),
    [
        ("deepseek", "https://api.deepseek.com"),
        ("openrouter", "https://openrouter.ai/api/v1"),
        ("nvidia", "https://integrate.api.nvidia.com/v1"),
        ("google", "https://generativelanguage.googleapis.com/v1beta/openai/"),
        ("groq", "https://api.groq.com/openai/v1"),
    ],
)
def test_provider_routes(provider: str, base_url: str) -> None:
    assert wrapper.PROVIDER_CONFIG[provider] == {"base_url": base_url, "api_key_env": KEY_ENV[provider]}


def test_route_key_names_match_the_settings_env_names(monkeypatch: pytest.MonkeyPatch) -> None:
    for provider, config in wrapper.PROVIDER_CONFIG.items():
        monkeypatch.setenv(config["api_key_env"], f"from-{provider}")
    get_settings.cache_clear()

    for provider in wrapper.PROVIDER_CONFIG:
        assert get_settings().api_key_for(provider) == f"from-{provider}"


def test_defaults_come_from_settings() -> None:
    assert wrapper.DEFAULT_PROVIDER == "nvidia"
    assert wrapper.DEFAULT_MODEL == KIMI
    assert get_settings().llm_daily_cap_usd == wrapper.DEFAULT_DAILY_LIMIT_USD


def test_defaults_follow_the_environment(reload_with_env) -> None:
    module = reload_with_env(wrapper, AGENT_PROVIDER="groq", AGENT_MODEL="openai/gpt-oss-120b")

    assert module.DEFAULT_PROVIDER == "groq"
    assert module.DEFAULT_MODEL == "openai/gpt-oss-120b"


# --- Client construction and key selection ---


@pytest.mark.parametrize("provider", list(KEY_ENV))
def test_client_uses_the_provider_url_and_key(fake_openai, api_keys, provider: str) -> None:
    wrapper._get_client(provider)  # type: ignore[arg-type]

    assert fake_openai.clients == [
        {
            "base_url": wrapper.PROVIDER_CONFIG[provider]["base_url"],
            "api_key": api_keys[provider],
            "max_retries": 0,
        }
    ]


def test_only_the_selected_providers_key_is_needed(fake_openai, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "only-groq")
    get_settings.cache_clear()

    wrapper._get_client("groq")

    assert fake_openai.clients[0]["api_key"] == "only-groq"
    with pytest.raises(LLMCallError):
        wrapper._get_client("nvidia")


async def test_real_sdk_client_accepts_the_kwargs(api_keys) -> None:
    client = wrapper._get_client("groq")
    try:
        assert isinstance(client, AsyncOpenAI)
        assert client.max_retries == 0
        assert client.api_key == api_keys["groq"]
        assert str(client.base_url).startswith("https://api.groq.com/openai/v1")
    finally:
        await client.close()


def test_unknown_provider_raises_value_error(fake_openai, api_keys) -> None:
    with pytest.raises(ValueError, match="Unknown provider: openai"):
        wrapper._get_client("openai")  # type: ignore[arg-type]
    assert fake_openai.clients == []


@pytest.mark.parametrize("value", [None, ""])
def test_missing_key_raises_a_clear_error(fake_openai, monkeypatch: pytest.MonkeyPatch, value) -> None:
    if value is not None:
        monkeypatch.setenv("NVIDIA_API_KEY", value)
    get_settings.cache_clear()

    with pytest.raises(LLMCallError, match="API key not configured for provider nvidia: NVIDIA_API_KEY not set"):
        wrapper._get_client("nvidia")
    assert fake_openai.clients == []


def test_missing_key_error_does_not_leak_other_keys(fake_openai, api_keys, monkeypatch) -> None:
    monkeypatch.delenv("NVIDIA_API_KEY")
    get_settings.cache_clear()

    with pytest.raises(LLMCallError) as excinfo:
        wrapper._get_client("nvidia")

    assert "test-key" not in str(excinfo.value)


# --- default_params ---


def test_model_default_params() -> None:
    assert wrapper._model_default_params(KIMI) == {"reasoning_effort": "low"}
    assert wrapper._model_default_params(NEMOTRON) == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
    }
    assert wrapper._model_default_params(PRICED) == {}
    assert wrapper._model_default_params("not-in-catalog") == {}


def test_model_default_params_copy_is_shallow() -> None:
    # NOTE: only the top-level dict is copied, so a caller or SDK that mutates extra_body would change
    # the catalog entry for every later call (app/llm/wrapper.py:117).
    params = wrapper._model_default_params(NEMOTRON)
    catalog_params = MODEL_CATALOG[NEMOTRON].default_params

    assert catalog_params is not None
    assert params is not catalog_params
    assert params["extra_body"] is catalog_params["extra_body"]


async def test_default_params_are_merged_into_the_request(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async, model=KIMI, provider="nvidia")
    await _call(redis_async, model=NEMOTRON, provider="nvidia")

    assert fake_openai.calls[0]["reasoning_effort"] == "low"
    assert fake_openai.calls[1]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}


async def test_model_without_default_params_sends_only_the_base_kwargs(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async)

    assert set(fake_openai.calls[0]) == {"model", "max_tokens", "messages"}


# --- llm_call ---


async def test_request_shape(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async)

    assert fake_openai.clients == [
        {"base_url": "https://api.deepseek.com", "api_key": api_keys["deepseek"], "max_retries": 0},
    ]
    assert fake_openai.calls == [
        {
            "model": PRICED,
            "max_tokens": 8192,
            "messages": [
                {"role": "system", "content": "system prompt"},
                {"role": "user", "content": "question"},
            ],
        }
    ]


async def test_max_tokens_override(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async, max_tokens=256)

    assert fake_openai.calls[0]["max_tokens"] == 256


async def test_default_provider_and_model_are_used(fake_openai, api_keys, redis_async) -> None:
    await wrapper.llm_call(model=wrapper.DEFAULT_MODEL, messages=[], system="s", redis_client=redis_async)

    assert fake_openai.clients[0]["base_url"] == "https://integrate.api.nvidia.com/v1"
    assert fake_openai.clients[0]["api_key"] == api_keys["nvidia"]
    assert fake_openai.calls[0]["model"] == KIMI


async def test_result(fake_openai, api_keys, redis_async) -> None:
    result = await _call(redis_async)

    assert result == {
        "content": "hello",
        "input_tokens": 1_000,
        "output_tokens": 500,
        "cost_usd": pytest.approx(0.0009),
        "model": PRICED,
    }


async def test_spend_is_recorded_after_a_call(fake_openai, api_keys, redis_async) -> None:
    assert await _spent(redis_async) is None

    await _call(redis_async)
    assert await _spent(redis_async) == pytest.approx(0.0009)

    await _call(redis_async)
    assert await _spent(redis_async) == pytest.approx(0.0018)


async def test_free_model_records_zero(fake_openai, api_keys, redis_async) -> None:
    result = await _call(redis_async, model=KIMI, provider="nvidia")

    assert result["cost_usd"] == 0.0
    assert await _spent(redis_async) == 0.0


async def test_unpriced_model_records_zero(fake_openai, api_keys, redis_async) -> None:
    # NOTE: a model missing from MODEL_CATALOG is billed by the provider but recorded as $0.00, so the
    # daily cap never sees it (app/llm/spend_tracker.py:57-64). Phase 3a fixes this.
    fake_openai.response = _response(prompt_tokens=10_000_000, completion_tokens=10_000_000)

    result = await _call(redis_async, model="unlisted-model", provider="openrouter")

    assert result["cost_usd"] == 0.0
    assert await _spent(redis_async) == 0.0


async def test_missing_usage_counts_as_zero_tokens(fake_openai, api_keys, redis_async) -> None:
    fake_openai.response = SimpleNamespace(usage=None, choices=[])

    result = await _call(redis_async)

    assert (result["input_tokens"], result["output_tokens"], result["cost_usd"]) == (0, 0, 0.0)
    assert result["content"] == ""


async def test_none_content_becomes_empty_string(fake_openai, api_keys, redis_async) -> None:
    fake_openai.response = _response(content=None)

    assert (await _call(redis_async))["content"] == ""


async def test_provider_error_is_wrapped_and_nothing_is_recorded(fake_openai, api_keys, redis_async) -> None:
    boom = RuntimeError("upstream 503")
    fake_openai.error = boom

    with pytest.raises(LLMCallError, match="deepseek API error during deepseek-flash call: upstream 503") as excinfo:
        await _call(redis_async)

    assert excinfo.value.original_error is boom
    assert excinfo.value.model == PRICED
    assert await _spent(redis_async) is None


async def test_missing_key_raises_before_any_request(fake_openai, redis_async) -> None:
    # NOTE: _get_client's LLMCallError is caught by llm_call's broad except and wrapped in a second
    # LLMCallError that calls it an "API error" (app/llm/wrapper.py:155-171).
    with pytest.raises(LLMCallError, match="DEEPSEEK_API_KEY not set") as excinfo:
        await _call(redis_async)

    assert "API error" in str(excinfo.value)
    assert isinstance(excinfo.value.original_error, LLMCallError)
    assert fake_openai.clients == []
    assert fake_openai.calls == []
    assert await _spent(redis_async) is None


async def test_unknown_provider_is_wrapped_as_llm_call_error(fake_openai, api_keys, redis_async) -> None:
    with pytest.raises(LLMCallError, match="Unknown provider: openai") as excinfo:
        await _call(redis_async, provider="openai")

    assert isinstance(excinfo.value.original_error, ValueError)


async def test_each_call_builds_a_new_client(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async)
    await _call(redis_async)

    assert len(fake_openai.clients) == 2


# --- Budget gate ---


async def test_exceeded_budget_blocks_the_call(fake_openai, api_keys, redis_async) -> None:
    await redis_async.set(SPEND_KEY, "1.0")

    with pytest.raises(BudgetExceededError) as excinfo:
        await _call(redis_async)

    assert excinfo.value.current_spend_usd == 1.0
    assert excinfo.value.limit_usd == get_settings().llm_daily_cap_usd
    assert excinfo.value.projected_cost_usd == 0.005
    assert fake_openai.clients == []
    assert fake_openai.calls == []
    assert await _spent(redis_async) == 1.0


async def test_budget_blocks_free_models_too(fake_openai, api_keys, redis_async) -> None:
    await redis_async.set(SPEND_KEY, "1.0")

    with pytest.raises(BudgetExceededError):
        await _call(redis_async, model=KIMI, provider="nvidia")

    assert fake_openai.calls == []


async def test_preflight_estimate_exactly_at_the_limit_is_allowed(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async, daily_limit_usd=0.005)

    assert len(fake_openai.calls) == 1


async def test_preflight_estimate_over_the_limit_is_blocked(fake_openai, api_keys, redis_async) -> None:
    with pytest.raises(BudgetExceededError) as excinfo:
        await _call(redis_async, daily_limit_usd=0.004)

    assert excinfo.value.limit_usd == 0.004
    assert fake_openai.calls == []


async def test_a_call_can_overshoot_the_cap(fake_openai, api_keys, redis_async) -> None:
    # NOTE: the gate checks a fixed $0.005 estimate, not the real cost, so the call that crosses the
    # cap is still made and recorded (app/llm/wrapper.py:121, 144-151, 179).
    fake_openai.response = _response(prompt_tokens=1_000_000, completion_tokens=1_000_000)  # $1.50

    await _call(redis_async)

    assert await _spent(redis_async) == pytest.approx(1.5)
    with pytest.raises(BudgetExceededError):
        await _call(redis_async)


# --- llm_call_with_persona_parsed (the path graph.py uses) ---


@pytest.fixture
def stub_persona(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    seen: list[tuple[str, dict]] = []

    def partition_raw(self, persona: str, data: dict) -> dict:
        seen.append((persona, data))
        return {"partitioned": True}

    def render_persona(self, persona: str, data: dict) -> str:
        return f"prompt for {persona}"

    monkeypatch.setattr(wrapper.DataPartitioner, "partition_raw", partition_raw)
    monkeypatch.setattr(wrapper.PersonaLoader, "render_persona", render_persona)
    return seen


async def _parsed(redis, model: str = KIMI, provider: str = "nvidia", **kwargs: Any):
    return await wrapper.llm_call_with_persona_parsed(
        persona_name="buffett",
        data_context={"ticker": "TEST"},
        redis_client=redis,
        provider=provider,  # type: ignore[arg-type]
        model=model,
        **kwargs,
    )


async def test_parsed_call_request(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content=make_verdict("BUY", 70).model_dump_json())

    verdict = await _parsed(redis_async)

    assert verdict.verdict == "BUY"
    assert verdict.confidence == 70
    assert stub_persona == [("buffett", {"ticker": "TEST"})]
    assert fake_openai.clients[0] == {
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key": api_keys["nvidia"],
        "max_retries": 0,
    }
    call = fake_openai.calls[0]
    assert call["model"] == KIMI
    assert call["max_tokens"] == 8192
    assert call["reasoning_effort"] == "low"
    assert call["messages"][0] == {"role": "system", "content": "prompt for buffett"}
    assert call["messages"][1]["role"] == "user"


async def test_parsed_call_forces_the_persona_name(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content=make_verdict(persona="soros").model_dump_json())

    assert (await _parsed(redis_async)).persona == "buffett"


async def test_parsed_call_strips_a_json_fence(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content=f"```json\n{make_verdict('PASS', 30).model_dump_json()}\n```")

    assert (await _parsed(redis_async)).verdict == "PASS"


async def test_parsed_call_records_spend(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content=make_verdict().model_dump_json())

    await _parsed(redis_async, model=PRICED, provider="deepseek")

    assert await _spent(redis_async) == pytest.approx(0.0009)


async def test_parsed_call_is_blocked_by_the_budget(fake_openai, api_keys, redis_async, stub_persona) -> None:
    await redis_async.set(SPEND_KEY, "1.0")

    with pytest.raises(BudgetExceededError):
        await _parsed(redis_async)

    assert stub_persona == []
    assert fake_openai.calls == []


async def test_parsed_call_missing_key(fake_openai, redis_async, stub_persona) -> None:
    with pytest.raises(LLMCallError, match="NVIDIA_API_KEY not set"):
        await _parsed(redis_async)

    assert fake_openai.calls == []


async def test_invalid_output_is_an_error_but_spend_is_kept(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content="I think you should buy.")

    with pytest.raises(LLMCallError, match="Failed to parse structured output for buffett"):
        await _parsed(redis_async, model=PRICED, provider="deepseek")

    assert await _spent(redis_async) == pytest.approx(0.0009)


async def test_parsed_call_with_no_choices_raises_index_error(fake_openai, api_keys, redis_async, stub_persona) -> None:
    # NOTE: llm_call guards empty choices but the parsed path indexes choices[0] directly, so an empty
    # response escapes as a bare IndexError instead of LLMCallError (app/llm/wrapper.py:325).
    fake_openai.response = SimpleNamespace(usage=None, choices=[])

    with pytest.raises(IndexError):
        await _parsed(redis_async)

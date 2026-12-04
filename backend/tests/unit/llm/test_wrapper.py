import asyncio
import logging
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any, get_args

import fakeredis
import httpx2
import openai
import pytest
from openai import AsyncOpenAI

from app.core.config import ProviderType, get_settings
from app.core.llm_config import MODEL_CATALOG
from app.llm import gateway, spend_tracker, wrapper
from app.llm.exceptions import (
    AllModelsUnavailableError,
    BudgetExceededError,
    LLMCallError,
    LLMErrorKind,
    UnknownModelError,
)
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
    closed: int = 0

    def __call__(self, **client_kwargs: Any) -> SimpleNamespace:
        self.clients.append(client_kwargs)
        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self._create)),
            close=self._close,
        )

    by_model: dict[str, Any] = field(default_factory=dict)

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.by_model.get(kwargs["model"], self.response)

    async def _close(self) -> None:
        self.closed += 1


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
    module = reload_with_env(wrapper, AGENT_PROVIDER="google", AGENT_MODEL="gemini-3.8-flash")

    assert module.DEFAULT_PROVIDER == "google"
    assert module.DEFAULT_MODEL == "gemini-3.8-flash"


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
    monkeypatch.setenv("GEMINI_API_KEY", "only-google")
    get_settings.cache_clear()

    wrapper._get_client("google")

    assert fake_openai.clients[0]["api_key"] == "only-google"
    with pytest.raises(LLMCallError):
        wrapper._get_client("nvidia")


async def test_real_sdk_client_accepts_the_kwargs(api_keys) -> None:
    client = wrapper._get_client("google")
    try:
        assert isinstance(client, AsyncOpenAI)
        assert client.max_retries == 0
        assert client.api_key == api_keys["google"]
        assert str(client.base_url).startswith("https://generativelanguage.googleapis.com/v1beta/openai/")
    finally:
        await client.close()


def test_unknown_provider_is_a_config_error(fake_openai, api_keys) -> None:
    with pytest.raises(LLMCallError, match="Unknown provider: openai") as excinfo:
        wrapper._get_client("openai")  # type: ignore[arg-type]

    assert excinfo.value.kind is LLMErrorKind.CONFIG
    assert fake_openai.clients == []


@pytest.mark.parametrize("value", [None, ""])
def test_missing_key_raises_a_clear_error(fake_openai, monkeypatch: pytest.MonkeyPatch, value) -> None:
    if value is not None:
        monkeypatch.setenv("NVIDIA_API_KEY", value)
    get_settings.cache_clear()

    with pytest.raises(LLMCallError, match="API key not configured for provider nvidia: NVIDIA_API_KEY not set") as e:
        wrapper._get_client("nvidia", KIMI)

    assert e.value.kind is LLMErrorKind.CONFIG
    assert e.value.model == KIMI
    assert e.value.original_error is None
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


def test_model_default_params_copy_is_deep() -> None:
    params = wrapper._model_default_params(NEMOTRON)
    catalog_params = MODEL_CATALOG[NEMOTRON].default_params

    assert catalog_params is not None
    assert params == catalog_params
    assert params is not catalog_params
    assert params["extra_body"] is not catalog_params["extra_body"]
    assert params["extra_body"]["chat_template_kwargs"] is not catalog_params["extra_body"]["chat_template_kwargs"]


async def test_mutating_a_request_does_not_change_the_catalog(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async, model=NEMOTRON, provider="nvidia")
    fake_openai.calls[0]["extra_body"]["chat_template_kwargs"]["enable_thinking"] = False

    await _call(redis_async, model=NEMOTRON, provider="nvidia")

    assert MODEL_CATALOG[NEMOTRON].default_params == {"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}}
    assert fake_openai.calls[1]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}


async def test_default_params_are_merged_into_the_request(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async, model=KIMI, provider="nvidia")
    await _call(redis_async, model=NEMOTRON, provider="nvidia")

    assert fake_openai.calls[0]["reasoning_effort"] == "low"
    assert fake_openai.calls[1]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}


async def test_default_params_cannot_override_reserved_fields(
    fake_openai, api_keys, redis_async, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = {
        "model": "other-model",
        "messages": [{"role": "system", "content": "replaced"}],
        "max_tokens": 1,
        "timeout": 0.001,
        "temperature": 0.2,
    }
    monkeypatch.setitem(MODEL_CATALOG, PRICED, replace(MODEL_CATALOG[PRICED], default_params=hostile))

    await _call(redis_async, max_tokens=256)

    call = fake_openai.calls[0]
    assert call["model"] == PRICED
    assert call["messages"][0] == {"role": "system", "content": "system prompt"}
    assert call["max_tokens"] == 256
    assert call["timeout"] == 60.0
    assert call["temperature"] == 0.2


async def test_model_without_default_params_sends_only_the_base_kwargs(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async)

    assert set(fake_openai.calls[0]) == {"model", "max_tokens", "messages", "timeout"}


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
            "timeout": 60.0,
        }
    ]


async def test_timeout_comes_from_settings(fake_openai, api_keys, redis_async, monkeypatch) -> None:
    monkeypatch.setenv("LLM_CALL_TIMEOUT_SECONDS", "12.5")
    get_settings.cache_clear()

    await _call(redis_async)

    assert fake_openai.calls[0]["timeout"] == 12.5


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


async def test_free_model_records_nothing(fake_openai, api_keys, redis_async) -> None:
    result = await _call(redis_async, model=KIMI, provider="nvidia")

    assert result["cost_usd"] == 0.0
    assert await _spent(redis_async) is None


async def test_unpriced_model_is_refused_before_any_request(fake_openai, api_keys, redis_async) -> None:
    with pytest.raises(UnknownModelError, match="unlisted-model") as excinfo:
        await _call(redis_async, model="unlisted-model", provider="openrouter")

    assert excinfo.value.kind is LLMErrorKind.CONFIG
    assert fake_openai.clients == []
    assert fake_openai.calls == []
    assert await _spent(redis_async) is None


async def test_missing_usage_counts_as_zero_tokens(fake_openai, api_keys, redis_async) -> None:
    fake_openai.response = SimpleNamespace(usage=None, choices=_response().choices)

    result = await _call(redis_async)

    assert (result["input_tokens"], result["output_tokens"], result["cost_usd"]) == (0, 0, 0.0)
    assert result["content"] == "hello"


async def test_none_content_becomes_empty_string(fake_openai, api_keys, redis_async) -> None:
    fake_openai.response = _response(content=None)

    assert (await _call(redis_async))["content"] == ""


async def test_empty_choices_is_bad_output_and_spend_is_kept(fake_openai, api_keys, redis_async) -> None:
    fake_openai.response = SimpleNamespace(usage=_response().usage, choices=[])

    with pytest.raises(LLMCallError, match="deepseek returned no choices for deepseek-flash") as excinfo:
        await _call(redis_async)

    assert excinfo.value.kind is LLMErrorKind.BAD_OUTPUT
    assert excinfo.value.model == PRICED
    assert await _spent(redis_async) == pytest.approx(0.0009)


async def test_provider_error_is_classified_and_nothing_is_recorded(fake_openai, api_keys, redis_async) -> None:
    boom = openai.RateLimitError(
        "Error code: 429 - slow down",
        response=httpx2.Response(429, headers={"Retry-After": "7"}, request=httpx2.Request("POST", "https://x.test")),
        body=None,
    )
    fake_openai.error = boom

    with pytest.raises(LLMCallError, match="deepseek API error \\(rate_limit\\) during deepseek-flash call") as excinfo:
        await _call(redis_async)

    assert excinfo.value.kind is LLMErrorKind.RATE_LIMIT
    assert excinfo.value.retry_after_seconds == 7.0
    assert excinfo.value.original_error is boom
    assert excinfo.value.model == PRICED
    assert excinfo.value.__cause__ is boom
    assert await _spent(redis_async) == pytest.approx(0.0)  # the reservation is released


async def test_unexpected_error_is_still_an_llm_call_error(fake_openai, api_keys, redis_async) -> None:
    boom = RuntimeError("something odd")
    fake_openai.error = boom

    with pytest.raises(LLMCallError, match="something odd") as excinfo:
        await _call(redis_async)

    assert excinfo.value.kind is LLMErrorKind.BAD_REQUEST
    assert excinfo.value.original_error is boom


async def test_missing_key_is_a_config_error_raised_before_any_request(fake_openai, redis_async) -> None:
    with pytest.raises(LLMCallError) as excinfo:
        await _call(redis_async)

    assert str(excinfo.value) == "API key not configured for provider deepseek: DEEPSEEK_API_KEY not set"
    assert excinfo.value.kind is LLMErrorKind.CONFIG
    assert excinfo.value.model == PRICED
    assert excinfo.value.original_error is None
    assert fake_openai.clients == []
    assert fake_openai.calls == []
    assert await _spent(redis_async) is None


async def test_llm_call_with_an_unknown_provider_is_a_config_error(fake_openai, api_keys, redis_async) -> None:
    with pytest.raises(LLMCallError, match="Unknown provider: openai") as excinfo:
        await _call(redis_async, provider="openai")

    assert excinfo.value.kind is LLMErrorKind.CONFIG
    assert fake_openai.calls == []


async def test_each_call_builds_a_new_client(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async)
    await _call(redis_async)

    assert len(fake_openai.clients) == 2


async def test_client_is_closed_after_success(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async)

    assert fake_openai.closed == 1


async def test_client_is_closed_after_a_provider_error(fake_openai, api_keys, redis_async) -> None:
    fake_openai.error = RuntimeError("boom")

    with pytest.raises(LLMCallError):
        await _call(redis_async)

    assert fake_openai.closed == 1


async def test_client_is_closed_when_the_output_is_bad(fake_openai, api_keys, redis_async) -> None:
    fake_openai.response = SimpleNamespace(usage=None, choices=[])

    with pytest.raises(LLMCallError):
        await _call(redis_async)

    assert fake_openai.closed == 1


# --- Real SDK client over a mock transport (no network) ---


@dataclass
class ScriptedTransport:
    """Real AsyncOpenAI clients whose HTTP layer answers every request with `response`."""

    response: httpx2.Response = field(default_factory=lambda: httpx2.Response(500))
    requests: list[httpx2.Request] = field(default_factory=list)
    clients: list[AsyncOpenAI] = field(default_factory=list)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.response

    def make_client(self, **kwargs: Any) -> AsyncOpenAI:
        client = AsyncOpenAI(**kwargs, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler)))
        self.clients.append(client)
        return client


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> ScriptedTransport:
    transport = ScriptedTransport()
    monkeypatch.setattr(wrapper, "AsyncOpenAI", transport.make_client)
    return transport


_COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "created": 0,
    "model": PRICED,
    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
    "usage": {"prompt_tokens": 1_000, "completion_tokens": 500, "total_tokens": 1_500},
}


async def test_real_sdk_call_succeeds_and_closes_the_client(sdk, api_keys, redis_async) -> None:
    sdk.response = httpx2.Response(200, json=_COMPLETION)

    result = await _call(redis_async)

    assert result["content"] == "hi"
    assert result["cost_usd"] == pytest.approx(0.0009)
    assert len(sdk.requests) == 1
    assert str(sdk.requests[0].url) == "https://api.deepseek.com/chat/completions"
    assert sdk.clients[0].is_closed()


@pytest.mark.parametrize(
    ("status", "headers", "kind", "retry_after"),
    [
        (429, {"Retry-After": "9"}, LLMErrorKind.RATE_LIMIT, 9.0),
        (503, {"Retry-After": "4"}, LLMErrorKind.TRANSIENT, 4.0),
        (500, {}, LLMErrorKind.TRANSIENT, None),
        (401, {}, LLMErrorKind.AUTH, None),
        (404, {}, LLMErrorKind.MODEL_GONE, None),
        (410, {}, LLMErrorKind.MODEL_GONE, None),
        (413, {}, LLMErrorKind.BAD_REQUEST, None),
    ],
)
async def test_real_sdk_errors_are_classified(  # noqa: PLR0917 - fixtures plus parametrize arguments
    sdk, api_keys, redis_async, status: int, headers: dict[str, str], kind: LLMErrorKind, retry_after: float | None,
) -> None:
    sdk.response = httpx2.Response(status, headers=headers, json={"error": {"message": "nope"}})

    with pytest.raises(LLMCallError) as excinfo:
        await _call(redis_async)

    assert excinfo.value.kind is kind
    assert excinfo.value.retry_after_seconds == retry_after
    assert len(sdk.requests) == 1  # max_retries=0: the SDK does not retry on its own
    assert sdk.clients[0].is_closed()
    assert await _spent(redis_async) == pytest.approx(0.0)


async def test_real_sdk_400_naming_an_unknown_model_is_model_gone(sdk, api_keys, redis_async) -> None:
    sdk.response = httpx2.Response(
        400, json={"error": {"message": "The model `deepseek-flash` does not exist", "code": "model_not_found"}},
    )

    with pytest.raises(LLMCallError) as excinfo:
        await _call(redis_async)

    assert excinfo.value.kind is LLMErrorKind.MODEL_GONE


async def test_real_sdk_timeout_is_transient(sdk, api_keys, redis_async, monkeypatch) -> None:
    def time_out(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(sdk, "handler", time_out)

    with pytest.raises(LLMCallError) as excinfo:
        await _call(redis_async)

    assert excinfo.value.kind is LLMErrorKind.TRANSIENT
    assert isinstance(excinfo.value.original_error, openai.APITimeoutError)
    assert sdk.clients[0].is_closed()


# --- Budget gate ---


# What _call reserves for PRICED: "system prompt" + "question" is 21 characters, so 5 input tokens,
# plus the full 8192-token output allowance.
ESTIMATE = (5 * 0.30 + 8192 * 1.20) / 1_000_000


def test_estimate_is_from_the_catalog_price() -> None:
    estimate = spend_tracker.estimate_call_cost(
        PRICED, "system prompt", [{"role": "user", "content": "question"}], 8192,
    )

    assert estimate == pytest.approx(ESTIMATE)
    assert spend_tracker.estimate_call_cost(KIMI, "x" * 10_000, [], 8192) == 0.0


async def test_exceeded_budget_blocks_the_call(fake_openai, api_keys, redis_async) -> None:
    await redis_async.set(SPEND_KEY, "1.0")

    with pytest.raises(BudgetExceededError) as excinfo:
        await _call(redis_async)

    assert excinfo.value.current_spend_usd == pytest.approx(1.0)
    assert excinfo.value.limit_usd == get_settings().llm_daily_cap_usd
    assert excinfo.value.projected_cost_usd == pytest.approx(ESTIMATE)
    assert excinfo.value.period == "daily"
    assert fake_openai.calls == []
    assert await _spent(redis_async) == pytest.approx(1.0)  # the refused reservation is rolled back


async def test_free_models_ignore_the_cap(fake_openai, api_keys, redis_async) -> None:
    await redis_async.set(SPEND_KEY, "1.0")

    await _call(redis_async, model=KIMI, provider="nvidia")

    assert len(fake_openai.calls) == 1
    assert await _spent(redis_async) == pytest.approx(1.0)


async def test_estimate_exactly_at_the_limit_is_allowed(fake_openai, api_keys, redis_async) -> None:
    await _call(redis_async, daily_limit_usd=ESTIMATE)

    assert len(fake_openai.calls) == 1


async def test_estimate_over_the_limit_is_blocked(fake_openai, api_keys, redis_async) -> None:
    with pytest.raises(BudgetExceededError) as excinfo:
        await _call(redis_async, daily_limit_usd=ESTIMATE * 0.99)

    assert excinfo.value.limit_usd == pytest.approx(ESTIMATE * 0.99)
    assert fake_openai.calls == []


async def test_reservation_settles_to_the_actual_cost(fake_openai, api_keys, redis_async) -> None:
    # The estimate assumes the full output allowance; the call used 500 tokens.
    await _call(redis_async)

    assert await _spent(redis_async) == pytest.approx(0.0009)


async def test_a_call_can_still_overshoot_when_usage_exceeds_the_estimate(fake_openai, api_keys, redis_async) -> None:
    # The estimate counts prompt characters / 4; a provider reporting far more tokens is settled in full.
    fake_openai.response = _response(prompt_tokens=1_000_000, completion_tokens=1_000_000)  # $1.50

    await _call(redis_async)

    assert await _spent(redis_async) == pytest.approx(1.5)
    with pytest.raises(BudgetExceededError):
        await _call(redis_async)


async def test_parallel_calls_cannot_jointly_overshoot(fake_openai, api_keys, redis_async) -> None:
    gate = asyncio.Event()
    all_arrived = asyncio.Event()
    arrived: list[str] = []
    original = fake_openai._create

    def arrive(outcome: str) -> None:
        arrived.append(outcome)
        if len(arrived) == 10:
            all_arrived.set()

    async def held(**kwargs: Any) -> Any:
        arrive("called")
        await gate.wait()  # every reservation is made before any call settles
        return await original(**kwargs)

    fake_openai._create = held  # type: ignore[method-assign]

    async def one() -> None:
        try:
            await _call(redis_async, daily_limit_usd=ESTIMATE * 3.5)
        except BudgetExceededError:
            arrive("refused")

    tasks = [asyncio.create_task(one()) for _ in range(10)]
    await all_arrived.wait()
    reserved = await _spent(redis_async)
    gate.set()
    await asyncio.gather(*tasks)

    assert arrived.count("called") == 3
    assert reserved == pytest.approx(ESTIMATE * 3)
    assert await _spent(redis_async) == pytest.approx(0.0009 * 3)


async def test_monthly_cap_blocks_a_paid_model_but_not_a_free_one(
    fake_openai, api_keys, redis_async, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(spend_tracker, "_month_key", lambda: "llm:spend:month:2026-12")
    await redis_async.set("llm:spend:month:2026-12", str(get_settings().llm_monthly_cap_usd))

    with pytest.raises(BudgetExceededError) as excinfo:
        await _call(redis_async)
    await _call(redis_async, model=KIMI, provider="nvidia")

    assert excinfo.value.period == "monthly"
    assert [c["model"] for c in fake_openai.calls] == [KIMI]
    assert await _spent(redis_async) == pytest.approx(0.0)  # the refused reservation is rolled back


async def test_spend_is_added_to_the_month(fake_openai, api_keys, redis_async, monkeypatch) -> None:
    monkeypatch.setattr(spend_tracker, "_month_key", lambda: "llm:spend:month:2026-12")

    await _call(redis_async)

    assert float(await redis_async.get("llm:spend:month:2026-12")) == pytest.approx(0.0009)
    assert 0 < await redis_async.ttl("llm:spend:month:2026-12") <= 40 * 86_400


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
    assert call["timeout"] == 60.0
    assert call["reasoning_effort"] == "low"
    assert call["messages"][0] == {"role": "system", "content": "prompt for buffett"}
    assert call["messages"][1]["role"] == "user"
    assert len(call["messages"]) == 2
    assert fake_openai.closed == 1


async def test_parsed_call_forces_the_persona_name(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content=make_verdict(persona="soros").model_dump_json())

    assert (await _parsed(redis_async)).persona == "buffett"


async def test_parsed_call_logs_which_model_served_the_persona(
    fake_openai, api_keys, redis_async, stub_persona, caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai.response = _response(content=make_verdict("BUY", 70).model_dump_json())

    with caplog.at_level(logging.INFO, logger=wrapper.__name__):
        await _parsed(redis_async)

    served = [r.getMessage() for r in caplog.records if "served by" in r.getMessage()]
    assert served == [f"[AGENT ROUTING] persona=buffett served by nvidia:{KIMI} attempts=1 tokens=1000/500"]
    assert "prompt for buffett" not in caplog.text


async def test_parsed_call_strips_a_json_fence(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content=f"```json\n{make_verdict('PASS', 30).model_dump_json()}\n```")

    assert (await _parsed(redis_async)).verdict == "PASS"


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_: float) -> None:
        pass

    monkeypatch.setattr(gateway, "_sleep", instant)


@pytest.fixture
def paid_only_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """The persona chain is just the priced DeepSeek model."""
    monkeypatch.setenv("AGENT_PROVIDER", "deepseek")
    monkeypatch.setenv("AGENT_MODEL", PRICED)
    monkeypatch.setenv("LLM_FALLBACK_MODELS", "")
    get_settings.cache_clear()


async def test_parsed_call_uses_the_chain_not_its_model_arguments(
    fake_openai, api_keys, redis_async, stub_persona, paid_only_chain,
) -> None:
    fake_openai.response = _response(content=make_verdict().model_dump_json())

    await _parsed(redis_async, model=KIMI, provider="nvidia")

    assert [c["model"] for c in fake_openai.calls] == [PRICED]
    assert fake_openai.clients[0]["base_url"] == "https://api.deepseek.com"


async def test_parsed_call_follows_the_persona_role_override(
    fake_openai, api_keys, redis_async, stub_persona, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_MODEL_PERSONA", f"nvidia:{NEMOTRON}")
    get_settings.cache_clear()
    fake_openai.response = _response(content=make_verdict().model_dump_json())

    await _parsed(redis_async)

    assert fake_openai.calls[0]["model"] == NEMOTRON


async def test_parsed_call_records_spend(fake_openai, api_keys, redis_async, stub_persona, paid_only_chain) -> None:
    fake_openai.response = _response(content=make_verdict().model_dump_json())

    await _parsed(redis_async)

    assert await _spent(redis_async) == pytest.approx(0.0009)


async def test_parsed_call_skips_a_paid_model_over_the_cap(
    fake_openai, api_keys, redis_async, stub_persona, paid_only_chain,
) -> None:
    await redis_async.set(SPEND_KEY, "1.0")

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await _parsed(redis_async)

    assert [a["outcome"] for a in excinfo.value.attempts] == ["skipped_budget"]
    assert fake_openai.calls == []


async def test_parsed_call_uses_free_models_over_the_cap(fake_openai, api_keys, redis_async, stub_persona) -> None:
    await redis_async.set(SPEND_KEY, "1.0")
    fake_openai.response = _response(content=make_verdict().model_dump_json())

    await _parsed(redis_async)

    assert [c["model"] for c in fake_openai.calls] == [KIMI]


async def test_parsed_call_with_no_keys_has_an_empty_chain(fake_openai, redis_async, stub_persona) -> None:
    with pytest.raises(AllModelsUnavailableError, match="empty chain"):
        await _parsed(redis_async)

    assert fake_openai.calls == []


async def test_invalid_output_fails_over_to_the_next_model(fake_openai, api_keys, redis_async, stub_persona) -> None:
    fake_openai.response = _response(content=make_verdict("BUY", 65).model_dump_json())
    fake_openai.by_model[KIMI] = _response(content="I think you should buy.")

    verdict = await _parsed(redis_async)

    assert verdict.verdict == "BUY"
    assert [c["model"] for c in fake_openai.calls] == [KIMI, NEMOTRON]


async def test_invalid_output_everywhere_is_all_models_unavailable_and_spend_is_kept(
    fake_openai, api_keys, redis_async, stub_persona, paid_only_chain,
) -> None:
    fake_openai.response = _response(content="I think you should buy.")

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await _parsed(redis_async)

    assert [a["outcome"] for a in excinfo.value.attempts] == ["invalid_output"]
    assert excinfo.value.earliest_until is None
    assert await _spent(redis_async) == pytest.approx(0.0009)


@pytest.mark.usefixtures("stub_persona", "paid_only_chain")
@pytest.mark.parametrize("content", [None, "", "{}", "[]", "```json\n```"])
async def test_empty_output_is_rejected(fake_openai, api_keys, redis_async, content) -> None:
    fake_openai.response = _response(content=content)

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await _parsed(redis_async)

    assert [a["outcome"] for a in excinfo.value.attempts] == ["invalid_output"]


async def test_parsed_call_with_no_choices_fails_over(
    fake_openai, api_keys, redis_async, stub_persona, paid_only_chain,
) -> None:
    fake_openai.response = SimpleNamespace(usage=None, choices=[])

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await _parsed(redis_async)

    assert [a["outcome"] for a in excinfo.value.attempts] == ["bad_output"]
    assert fake_openai.closed == 1


@pytest.mark.usefixtures("stub_persona", "paid_only_chain", "no_sleep")
async def test_parsed_call_provider_error_is_retried_then_failed_over(fake_openai, api_keys, redis_async) -> None:
    fake_openai.error = openai.APIConnectionError(request=httpx2.Request("POST", "https://x.test"))

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await _parsed(redis_async)

    assert [a["outcome"] for a in excinfo.value.attempts] == ["transient", "transient"]
    assert fake_openai.closed == 2


def test_parse_verdict_rejects_non_objects() -> None:
    with pytest.raises(TypeError):
        wrapper._parse_verdict("[]", "buffett")

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import fakeredis
import httpx2
import openai
import pytest

from app.core.config import get_settings
from app.llm import gateway, limiter, spend_tracker, wrapper
from app.llm.exceptions import AllModelsUnavailableError, LLMErrorKind
from app.llm.gateway import LLMMode, ModelState, ModelStatus

# Models whose recorded quotas fit a default 8192-token request.
PRIMARY = ("nvidia", "moonshotai/kimi-k3.1-pro")
SECOND = ("google", "gemini-3.5-flash-lite")
THIRD = ("nvidia", "minimaxai/minimax-m3.1-flash")
PAID = ("deepseek", "deepseek-flash")
T0 = 1_800_000_000.0

KEY_ENV = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "google": "GEMINI_API_KEY",
}


def _ref(entry: tuple[str, str]) -> str:
    return f"{entry[0]}:{entry[1]}"


def _status(status: int, headers: dict[str, str] | None = None, message: str = "error") -> openai.APIStatusError:
    response = httpx2.Response(status, headers=headers, request=httpx2.Request("POST", "https://llm.test"))
    cls = {429: openai.RateLimitError, 401: openai.AuthenticationError, 404: openai.NotFoundError}.get(
        status, openai.APIStatusError,
    )
    return cls(message, response=response, body=None)


def _response(content: str | None = "answer") -> SimpleNamespace:
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=1_000, completion_tokens=500),
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


@dataclass
class ScriptedClient:
    """Stands in for openai.AsyncOpenAI. Each model answers from its own queue; an empty queue answers "answer"."""

    script: dict[str, list[Any]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def on(self, entry: tuple[str, str], *outcomes: Any) -> None:
        self.script.setdefault(entry[1], []).extend(outcomes)

    def __call__(self, **_: Any) -> SimpleNamespace:
        completions = SimpleNamespace(create=self._create)
        return SimpleNamespace(chat=SimpleNamespace(completions=completions), close=self._close)

    async def _create(self, **kwargs: Any) -> Any:
        model = kwargs["model"]
        self.calls.append(model)
        queue = self.script.get(model) or []
        outcome = queue.pop(0) if queue else _response()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def _close(self) -> None:
        pass


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def chain_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A three-model chain with every provider key set."""
    monkeypatch.setenv("AGENT_PROVIDER", PRIMARY[0])
    monkeypatch.setenv("AGENT_MODEL", PRIMARY[1])
    monkeypatch.setenv("LLM_FALLBACK_MODELS", f"{_ref(SECOND)},{_ref(THIRD)}")
    for env_name in KEY_ENV.values():
        monkeypatch.setenv(env_name, "test-key")
    get_settings.cache_clear()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> ScriptedClient:
    fake = ScriptedClient()
    monkeypatch.setattr(wrapper, "AsyncOpenAI", fake)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(gateway, "_now", clock)
    return clock


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    seen: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        seen.append(seconds)

    monkeypatch.setattr(gateway, "_sleep", fake_sleep)
    return seen


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "_warned", set())


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def redis_async(server: fakeredis.FakeServer) -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(server=server)


@pytest.fixture
def gw(chain_env, client, clock, sleeps, redis_async):
    """Shortcut: run gateway.complete against the scripted chain."""

    async def run(**kwargs: Any) -> dict[str, Any]:
        return await gateway.complete(redis_async, messages=[{"role": "user", "content": "q"}], system="s", **kwargs)

    return run


async def _state(redis, entry: tuple[str, str]) -> ModelState:
    return await gateway.get_state(redis, *entry)


# --- resolve_chain ---


def test_chain_is_primary_then_fallbacks(chain_env) -> None:
    assert gateway.resolve_chain() == [PRIMARY, SECOND, THIRD]


def test_role_override_replaces_the_primary(chain_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL_PERSONA", _ref(THIRD))
    get_settings.cache_clear()

    # The override takes the primary's place; AGENT_MODEL is not appended.
    assert gateway.resolve_chain("persona") == [THIRD, SECOND]
    assert gateway.resolve_chain("explainer") == [PRIMARY, SECOND, THIRD]


def test_chain_is_deduplicated(chain_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_FALLBACK_MODELS", f"{_ref(SECOND)},{_ref(PRIMARY)},{_ref(SECOND)},{_ref(THIRD)}")
    get_settings.cache_clear()

    assert gateway.resolve_chain() == [PRIMARY, SECOND, THIRD]


def test_entry_not_in_the_catalog_is_skipped_with_one_warning(
    chain_env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("LLM_FALLBACK_MODELS", f"google:not-a-real-model,{_ref(SECOND)}")
    get_settings.cache_clear()

    with caplog.at_level(logging.WARNING, logger=gateway.__name__):
        assert gateway.resolve_chain() == [PRIMARY, SECOND]
        assert gateway.resolve_chain() == [PRIMARY, SECOND]

    warnings = [r for r in caplog.records if "not-a-real-model" in r.getMessage()]
    assert len(warnings) == 1
    assert "MODEL_CATALOG" in warnings[0].getMessage()


def test_entry_without_a_key_is_skipped_with_one_warning(
    chain_env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY")
    get_settings.cache_clear()

    with caplog.at_level(logging.WARNING, logger=gateway.__name__):
        assert gateway.resolve_chain() == [PRIMARY, THIRD]
        assert gateway.resolve_chain() == [PRIMARY, THIRD]

    warnings = [r for r in caplog.records if "no API key" in r.getMessage()]
    assert len(warnings) == 1
    assert "test-key" not in caplog.text


def test_default_chain_resolves_completely(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_name in KEY_ENV.values():
        monkeypatch.setenv(env_name, "test-key")
    get_settings.cache_clear()
    s = get_settings()

    assert gateway.resolve_chain() == [(s.agent_provider, s.agent_model), *s.fallback_models]


def test_default_persona_chain_is_three_nvidia_then_three_google_models(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_name in KEY_ENV.values():
        monkeypatch.setenv(env_name, "test-key")
    get_settings.cache_clear()

    assert gateway.resolve_chain("persona") == [
        ("nvidia", "moonshotai/kimi-k3.1-pro"),
        ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
        ("nvidia", "minimaxai/minimax-m3.1-flash"),
        ("google", "gemini-4-hydrogen"),
        ("google", "gemini-3.8-flash"),
        ("google", "gemini-3.5-flash-lite"),
    ]


# --- State ---


async def test_unknown_model_state_is_ok(redis_async) -> None:
    state = await _state(redis_async, PRIMARY)

    assert state == ModelState()
    assert not state.blocked(T0)


async def test_cooldown_round_trip(redis_async) -> None:
    until = await gateway.mark_cooldown(redis_async, *PRIMARY, 30, LLMErrorKind.RATE_LIMIT, now=T0)

    state = await _state(redis_async, PRIMARY)
    assert until == T0 + 30
    assert state == ModelState(ModelStatus.COOLDOWN, T0 + 30, 0, "rate_limit", T0)
    assert state.blocked(T0 + 29.9)
    assert not state.blocked(T0 + 30)


async def test_state_key_and_expiry(redis_async) -> None:
    await gateway.mark_unavailable(redis_async, *PRIMARY, 60, LLMErrorKind.MODEL_GONE, now=T0)

    key = f"llm:state:{PRIMARY[0]}:{PRIMARY[1]}"
    assert await redis_async.hget(key, "status") == b"unavailable"
    assert 0 < await redis_async.ttl(key) <= 7 * 86_400


async def test_record_failure_counts_and_mark_ok_resets(redis_async) -> None:
    assert await gateway.record_failure(redis_async, *PRIMARY, LLMErrorKind.TRANSIENT, now=T0) == 1
    assert await gateway.record_failure(redis_async, *PRIMARY, LLMErrorKind.TRANSIENT, now=T0) == 2
    await gateway.mark_cooldown(redis_async, *PRIMARY, 10, LLMErrorKind.TRANSIENT, now=T0)

    await gateway.mark_ok(redis_async, *PRIMARY, now=T0 + 20)

    assert await _state(redis_async, PRIMARY) == ModelState(ModelStatus.OK, 0.0, 0, "transient", T0 + 20)


# --- Success ---


async def test_success_on_the_primary(gw, client, redis_async) -> None:
    result = await gw()

    assert client.calls == [PRIMARY[1]]
    assert result["content"] == "answer"
    assert (result["provider"], result["model"]) == PRIMARY
    assert [(a["model"], a["outcome"]) for a in result["attempts"]] == [(PRIMARY[1], "ok")]
    assert result["attempts"][0]["latency_seconds"] >= 0
    assert (await _state(redis_async, PRIMARY)).status is ModelStatus.OK


async def test_max_tokens_is_passed_through(gw, client, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    original = client._create

    async def spy(**kwargs: Any) -> Any:
        seen.append(kwargs)
        return await original(**kwargs)

    monkeypatch.setattr(client, "_create", spy)

    await gw(max_tokens=123)

    assert seen[0]["max_tokens"] == 123


# --- RATE_LIMIT ---


async def test_429_with_retry_after_cools_down_for_that_long(gw, client, redis_async) -> None:
    client.on(PRIMARY, _status(429, {"Retry-After": "45"}))

    result = await gw()

    assert client.calls == [PRIMARY[1], SECOND[1]]
    assert result["model"] == SECOND[1]
    assert [a["outcome"] for a in result["attempts"]] == ["rate_limit", "ok"]
    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.until, state.last_error_kind) == (ModelStatus.COOLDOWN, T0 + 45, "rate_limit")


async def test_429_without_retry_after_uses_the_default_cooldown(gw, client, redis_async) -> None:
    client.on(PRIMARY, _status(429))

    await gw()

    assert (await _state(redis_async, PRIMARY)).until == T0 + 60


async def test_default_cooldown_follows_the_setting(gw, client, redis_async, monkeypatch) -> None:
    monkeypatch.setenv("LLM_COOLDOWN_DEFAULT_SECONDS", "5")
    get_settings.cache_clear()
    client.on(PRIMARY, _status(429))

    await gw()

    assert (await _state(redis_async, PRIMARY)).until == T0 + 5


async def test_recovered_primary_is_used_again_after_its_cooldown(gw, client, clock, redis_async) -> None:
    client.on(PRIMARY, _status(429, {"Retry-After": "30"}))
    await gw()

    clock.now = T0 + 29
    during = await gw()
    clock.now = T0 + 30
    after = await gw()

    assert during["model"] == SECOND[1]
    assert [a["outcome"] for a in during["attempts"]] == ["skipped_cooldown", "ok"]
    assert after["model"] == PRIMARY[1]
    assert client.calls == [PRIMARY[1], SECOND[1], SECOND[1], PRIMARY[1]]
    assert (await _state(redis_async, PRIMARY)).status is ModelStatus.OK


# --- TRANSIENT and the circuit breaker ---


async def test_503_is_retried_once_then_fails_over(gw, client, sleeps, redis_async) -> None:
    client.on(PRIMARY, _status(503), _status(503))

    result = await gw()

    assert client.calls == [PRIMARY[1], PRIMARY[1], SECOND[1]]
    assert len(sleeps) == 1
    assert 1.0 <= sleeps[0] <= 1.5
    assert [a["outcome"] for a in result["attempts"]] == ["transient", "transient", "ok"]
    state = await _state(redis_async, PRIMARY)
    # Both errors count toward the breaker; two is still below the default of three.
    assert (state.status, state.consecutive_failures, state.last_error_kind) == (ModelStatus.OK, 2, "transient")


async def test_503_then_success_stays_on_the_primary(gw, client, redis_async) -> None:
    await gateway.record_failure(redis_async, *PRIMARY, LLMErrorKind.TRANSIENT)
    client.on(PRIMARY, _status(503))

    result = await gw()

    assert result["model"] == PRIMARY[1]
    assert client.calls == [PRIMARY[1], PRIMARY[1]]
    assert (await _state(redis_async, PRIMARY)).consecutive_failures == 0


async def test_timeout_is_transient(gw, client) -> None:
    client.on(PRIMARY, openai.APITimeoutError(request=httpx2.Request("POST", "https://llm.test")), _response("late"))

    result = await gw()

    assert (result["model"], result["content"]) == (PRIMARY[1], "late")


async def test_three_transient_errors_open_the_breaker_and_the_next_call_skips_the_model(
    gw, client, sleeps, redis_async,
) -> None:
    client.on(PRIMARY, _status(503), _status(503), _status(500))

    first = await gw()  # errors 1 and 2 (the retry), then fails over
    second = await gw()  # error 3 opens the breaker: no retry, straight to the fallback

    assert [a["outcome"] for a in first["attempts"]] == ["transient", "transient", "ok"]
    assert [a["outcome"] for a in second["attempts"]] == ["transient", "ok"]
    assert len(sleeps) == 1
    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.until, state.consecutive_failures, state.breaker) == (
        ModelStatus.COOLDOWN, T0 + 120, 3, True,
    )

    client.calls.clear()
    third = await gw()
    assert client.calls == [SECOND[1]]
    assert [a["outcome"] for a in third["attempts"]] == ["skipped_cooldown", "ok"]


async def test_errors_older_than_the_window_do_not_count(gw, client, clock, redis_async) -> None:
    client.on(PRIMARY, _status(503), _status(503))
    await gw()  # two errors at T0
    clock.now = T0 + 61
    client.on(PRIMARY, _status(503))

    result = await gw()  # one error at T0+61, then the retry succeeds

    assert result["model"] == PRIMARY[1]
    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.consecutive_failures) == (ModelStatus.OK, 0)


async def test_window_and_threshold_follow_the_settings(gw, client, clock, redis_async, monkeypatch) -> None:
    monkeypatch.setenv("LLM_BREAKER_FAILURES", "2")
    monkeypatch.setenv("LLM_BREAKER_WINDOW_SECONDS", "10")
    monkeypatch.setenv("LLM_BREAKER_COOLDOWN_SECONDS", "30")
    get_settings.cache_clear()
    assert await gateway.record_failure(redis_async, *PRIMARY, LLMErrorKind.TRANSIENT, now=T0 - 11) == 1
    client.on(PRIMARY, _status(503), _status(503))

    await gw()

    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.until) == (ModelStatus.COOLDOWN, T0 + 30)


async def test_a_success_resets_the_count(gw, client, redis_async) -> None:
    client.on(PRIMARY, _status(503), _status(503))
    await gw()  # two errors
    await gw()  # success on the primary resets the count
    client.on(PRIMARY, _status(503))

    result = await gw()  # one new error is below the threshold, so the retry goes ahead

    assert result["model"] == PRIMARY[1]
    assert await gateway.recent_failures(redis_async, *PRIMARY) == 0
    assert (await _state(redis_async, PRIMARY)).status is ModelStatus.OK


async def test_after_the_cooldown_the_model_is_tried_again_and_a_success_closes_the_breaker(
    gw, client, clock, redis_async,
) -> None:
    client.on(PRIMARY, _status(503), _status(503), _status(503))
    await gw()
    await gw()  # breaker open until T0+120
    clock.now = T0 + 120

    result = await gw()

    assert result["model"] == PRIMARY[1]
    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.breaker, state.consecutive_failures) == (ModelStatus.OK, False, 0)


async def test_one_failure_after_the_cooldown_reopens_the_breaker(gw, client, clock, sleeps, redis_async) -> None:
    client.on(PRIMARY, _status(503), _status(503), _status(503))
    await gw()
    await gw()
    clock.now = T0 + 121  # the earlier errors are outside the window by now
    client.on(PRIMARY, _status(503))
    client.calls.clear()

    result = await gw()

    assert client.calls == [PRIMARY[1], SECOND[1]]  # half-open: one try, no retry
    assert [a["outcome"] for a in result["attempts"]] == ["transient", "ok"]
    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.until, state.breaker) == (ModelStatus.COOLDOWN, T0 + 121 + 120, True)


async def test_an_expired_rate_limit_cooldown_is_not_half_open(gw, client, clock, redis_async) -> None:
    client.on(PRIMARY, _status(429, {"Retry-After": "30"}))
    await gw()
    clock.now = T0 + 31
    client.on(PRIMARY, _status(503), _status(503))

    await gw()  # two transient errors after a 429 cooldown: below the threshold, no breaker

    state = await _state(redis_async, PRIMARY)
    assert not state.blocked(clock.now)
    assert state.breaker is False


async def test_retry_is_skipped_when_the_breaker_opened_during_the_backoff(
    gw, client, redis_async, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def other_worker_opens_it(_seconds: float) -> None:
        await gateway.mark_cooldown(redis_async, *PRIMARY, 120, LLMErrorKind.TRANSIENT, now=T0, breaker=True)

    monkeypatch.setattr(gateway, "_sleep", other_worker_opens_it)
    client.on(PRIMARY, _status(503))

    result = await gw()

    assert client.calls == [PRIMARY[1], SECOND[1]]
    assert result["model"] == SECOND[1]


async def test_an_error_while_another_worker_opened_the_breaker_keeps_its_expiry(gw, redis_async) -> None:
    await gateway.mark_cooldown(redis_async, *PRIMARY, 50, LLMErrorKind.TRANSIENT, now=T0, breaker=True)

    until = await gateway._handle_failure(
        redis_async, *PRIMARY, gateway.LLMCallError("boom", kind=LLMErrorKind.TRANSIENT),
    )

    assert until == T0 + 50


# --- MODEL_GONE ---


async def test_410_marks_unavailable_for_6h_and_is_skipped_next_call(
    gw, client, clock, redis_async, caplog: pytest.LogCaptureFixture,
) -> None:
    client.on(PRIMARY, _status(410))

    with caplog.at_level(logging.ERROR, logger=gateway.__name__):
        first = await gw()

    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.until, state.last_error_kind) == (ModelStatus.UNAVAILABLE, T0 + 6 * 3600, "model_gone")
    assert first["model"] == SECOND[1]
    assert any(r.levelno == logging.ERROR and PRIMARY[1] in r.getMessage() for r in caplog.records)

    clock.now = T0 + 5 * 3600
    client.calls.clear()
    second = await gw()

    assert client.calls == [SECOND[1]]
    assert second["attempts"][0]["outcome"] == "skipped_unavailable"


async def test_400_naming_an_unknown_model_is_model_gone(gw, client, redis_async) -> None:
    client.on(PRIMARY, _status(400, message="The model `x` has been decommissioned"))

    await gw()

    assert (await _state(redis_async, PRIMARY)).status is ModelStatus.UNAVAILABLE


# --- AUTH / CONFIG ---


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_error_marks_unavailable_for_24h(
    gw, client, redis_async, caplog: pytest.LogCaptureFixture, status: int,
) -> None:
    client.on(PRIMARY, _status(status))

    with caplog.at_level(logging.ERROR, logger=gateway.__name__):
        result = await gw()

    state = await _state(redis_async, PRIMARY)
    assert (state.status, state.until, state.last_error_kind) == (ModelStatus.UNAVAILABLE, T0 + 86_400, "auth")
    assert result["model"] == SECOND[1]
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert "test-key" not in caplog.text


# --- BAD_REQUEST / BAD_OUTPUT / validate ---


async def test_bad_request_fails_over_without_marking_the_model(gw, client, redis_async) -> None:
    client.on(PRIMARY, _status(413))

    first = await gw()
    second = await gw()

    assert first["model"] == SECOND[1]
    assert second["model"] == PRIMARY[1]
    assert await _state(redis_async, PRIMARY) == ModelState(ModelStatus.OK, 0.0, 0, None, T0)


async def test_empty_choices_fail_over_without_marking_the_model(gw, client, redis_async) -> None:
    client.on(PRIMARY, SimpleNamespace(usage=None, choices=[]))

    result = await gw()

    assert [a["outcome"] for a in result["attempts"]] == ["bad_output", "ok"]
    assert (await _state(redis_async, PRIMARY)).status is ModelStatus.OK


async def test_validate_returning_false_moves_to_the_next_model(gw, client, redis_async) -> None:
    client.on(PRIMARY, _response("not json"))

    result = await gw(validate=lambda content: content != "not json")

    assert client.calls == [PRIMARY[1], SECOND[1]]
    assert [a["outcome"] for a in result["attempts"]] == ["invalid_output", "ok"]
    assert (await _state(redis_async, PRIMARY)).consecutive_failures == 0


async def test_validate_raising_moves_to_the_next_model(gw, client) -> None:
    client.on(PRIMARY, _response("not json"))

    def validate(content: str) -> None:
        if content == "not json":
            raise ValueError("bad")

    result = await gw(validate=validate)

    assert result["model"] == SECOND[1]


async def test_validate_returning_none_accepts(gw, client) -> None:
    result = await gw(validate=lambda _content: None)

    assert result["model"] == PRIMARY[1]


# --- All models fail ---


async def test_all_models_failing_raises_with_attempts_and_earliest_expiry(gw, client) -> None:
    client.on(PRIMARY, _status(429, {"Retry-After": "90"}))
    client.on(SECOND, _status(429, {"Retry-After": "20"}))
    client.on(THIRD, _status(410))

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await gw()

    assert excinfo.value.earliest_until == T0 + 20
    assert [(a["model"], a["outcome"]) for a in excinfo.value.attempts] == [
        (PRIMARY[1], "rate_limit"), (SECOND[1], "rate_limit"), (THIRD[1], "model_gone"),
    ]


async def test_all_models_skipped_reports_the_earliest_cooldown(gw, client, redis_async) -> None:
    await gateway.mark_cooldown(redis_async, *PRIMARY, 50, LLMErrorKind.RATE_LIMIT)
    await gateway.mark_cooldown(redis_async, *SECOND, 40, LLMErrorKind.RATE_LIMIT)
    await gateway.mark_unavailable(redis_async, *THIRD, 3600, LLMErrorKind.MODEL_GONE)

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await gw()

    assert client.calls == []
    assert excinfo.value.earliest_until == T0 + 40


async def test_all_models_failing_per_call_has_no_expiry(gw, client) -> None:
    for entry in (PRIMARY, SECOND, THIRD):
        client.on(entry, _status(413))

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await gw()

    assert excinfo.value.earliest_until is None
    assert len(excinfo.value.attempts) == 3


async def test_empty_chain_raises(gw, client, monkeypatch: pytest.MonkeyPatch) -> None:
    for env_name in KEY_ENV.values():
        monkeypatch.delenv(env_name)
    get_settings.cache_clear()

    with pytest.raises(AllModelsUnavailableError, match="empty chain") as excinfo:
        await gw()

    assert excinfo.value.attempts == []
    assert client.calls == []


# --- Budget ---


@pytest.fixture
def paid_primary(chain_env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spend_tracker, "_today_key", lambda: "llm:spend:test")
    monkeypatch.setattr(spend_tracker, "_month_key", lambda: "llm:spend:month:test")
    monkeypatch.setenv("AGENT_PROVIDER", PAID[0])
    monkeypatch.setenv("AGENT_MODEL", PAID[1])
    get_settings.cache_clear()


@pytest.mark.usefixtures("paid_primary")
@pytest.mark.parametrize("key", ["llm:spend:test", "llm:spend:month:test"], ids=["daily", "monthly"])
async def test_paid_model_over_a_cap_is_skipped_for_a_free_one(gw, client, redis_async, key: str) -> None:
    await redis_async.set(key, "100")

    result = await gw()

    assert client.calls == [SECOND[1]]
    assert [a["outcome"] for a in result["attempts"]] == ["skipped_budget", "ok"]
    assert (await _state(redis_async, PAID)).status is ModelStatus.OK  # a budget skip is not a cooldown


@pytest.mark.usefixtures("paid_primary")
async def test_budget_lost_to_a_parallel_call_is_also_skipped(
    gw, client, redis_async, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await redis_async.set("llm:spend:test", "100")

    async def stale_peek(self, amount_usd: float) -> bool:
        return True  # the cheap check passed, then another worker took the budget

    monkeypatch.setattr(spend_tracker.SpendTracker, "async_can_afford", stale_peek)

    result = await gw()

    assert client.calls == [SECOND[1]]
    assert [a["outcome"] for a in result["attempts"]] == ["skipped_budget", "ok"]
    assert float(await redis_async.get("llm:spend:test")) == pytest.approx(100)


async def test_unpriced_chain_entry_is_skipped_with_an_error(
    chain_env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("LLM_FALLBACK_MODELS", f"openrouter:brand-new/model,{_ref(SECOND)}")
    get_settings.cache_clear()

    with caplog.at_level(logging.ERROR, logger=gateway.__name__):
        assert gateway.resolve_chain() == [PRIMARY, SECOND]

    assert any(r.levelno == logging.ERROR and "brand-new/model" in r.getMessage() for r in caplog.records)


async def test_spend_is_recorded_for_the_model_that_answered(gw, client, redis_async, monkeypatch) -> None:
    monkeypatch.setattr(spend_tracker, "_today_key", lambda: "llm:spend:test")
    monkeypatch.setenv("AGENT_PROVIDER", PAID[0])
    monkeypatch.setenv("AGENT_MODEL", PAID[1])
    get_settings.cache_clear()

    result = await gw()

    assert result["cost_usd"] == pytest.approx(0.0009)
    assert float(await redis_async.get("llm:spend:test")) == pytest.approx(0.0009)


# --- Client-side rate limiter ---


async def _fill(redis, entry: tuple[str, str], count: int, at: float) -> None:
    for _ in range(count):
        assert (await limiter.try_acquire(redis, *entry, 1, now=at)).ok


async def test_chain_skips_a_rate_limited_model_and_uses_the_next(gw, client, redis_async) -> None:
    await _fill(redis_async, PRIMARY, 40, at=T0 - 10)  # NVIDIA's provider-wide 40/min, so THIRD is full too

    result = await gw()

    assert client.calls == [SECOND[1]]
    assert [a["outcome"] for a in result["attempts"]] == ["skipped_rate_limit", "ok"]
    assert (await _state(redis_async, PRIMARY)).status is ModelStatus.OK  # a limiter skip is not a cooldown


async def test_waits_for_the_shortest_window_and_walks_the_chain_again(
    gw, client, clock, redis_async, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _fill(redis_async, PRIMARY, 40, at=T0 - 50)  # frees at T0 + 10
    await _fill(redis_async, SECOND, 15, at=T0 - 30)  # frees at T0 + 30
    slept: list[float] = []

    async def advance(seconds: float) -> None:
        slept.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(gateway, "_sleep", advance)

    result = await gw()

    assert slept == [pytest.approx(10)]
    assert result["model"] == PRIMARY[1]
    assert client.calls == [PRIMARY[1]]
    assert [a["outcome"] for a in result["attempts"]] == [
        "skipped_rate_limit", "skipped_rate_limit", "skipped_rate_limit", "ok",
    ]


async def test_still_limited_after_the_wait_raises_with_the_earliest_expiry(gw, client, redis_async, sleeps) -> None:
    await _fill(redis_async, PRIMARY, 40, at=T0 - 50)
    await _fill(redis_async, SECOND, 15, at=T0 - 30)

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await gw()  # the fake sleep does not move the clock, so the second pass is limited too

    assert sleeps == [pytest.approx(10)]
    assert excinfo.value.earliest_until == pytest.approx(T0 + 10)
    assert len(excinfo.value.attempts) == 6
    assert client.calls == []


async def test_does_not_wait_longer_than_the_maximum(gw, client, redis_async, sleeps, monkeypatch) -> None:
    monkeypatch.setenv("LLM_LIMITER_MAX_WAIT_SECONDS", "5")
    get_settings.cache_clear()
    await _fill(redis_async, PRIMARY, 40, at=T0 - 50)
    await _fill(redis_async, SECOND, 15, at=T0 - 30)

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await gw()

    assert sleeps == []
    assert excinfo.value.earliest_until == pytest.approx(T0 + 10)


async def test_no_limiter_wait_when_a_model_was_actually_called(gw, client, redis_async, sleeps) -> None:
    await _fill(redis_async, PRIMARY, 40, at=T0 - 50)
    client.on(SECOND, _status(413))

    with pytest.raises(AllModelsUnavailableError):
        await gw()

    assert sleeps == []


async def test_a_request_that_can_never_fit_is_skipped_without_waiting(
    gw, client, sleeps, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # Both Google models allow 250,000 tokens per minute; ask for more output than that.
    monkeypatch.setenv("LLM_FALLBACK_MODELS", "google:gemini-3.5-flash-lite")
    monkeypatch.setenv("AGENT_PROVIDER", "google")
    monkeypatch.setenv("AGENT_MODEL", "gemini-3.8-flash")
    get_settings.cache_clear()

    with caplog.at_level(logging.WARNING, logger=gateway.__name__), pytest.raises(AllModelsUnavailableError) as e:
        await gw(max_tokens=300_000)

    assert client.calls == []
    assert sleeps == []
    assert e.value.earliest_until is None
    assert sum("exceeds its token limit" in r.getMessage() for r in caplog.records) == 2


async def test_real_token_usage_replaces_the_estimate(gw, client, redis_async) -> None:
    await _fill(redis_async, PRIMARY, 40, at=T0 - 10)  # NVIDIA has no token limit; SECOND does

    result = await gw(max_tokens=100)

    assert result["model"] == SECOND[1]

    tokens = await redis_async.zrange(f"llm:rl:model:{SECOND[0]}:{SECOND[1]}:tok", 0, -1)
    assert [t.decode().rsplit(":", 1)[1] for t in tokens] == ["1500"]
    assert await redis_async.keys(f"llm:rl:model:{PRIMARY[0]}:*:tok") == []


async def test_429_still_cools_down_when_the_limiter_allowed_the_call(gw, client, redis_async) -> None:
    client.on(PRIMARY, _status(429, {"Retry-After": "12"}))

    await gw()

    assert (await _state(redis_async, PRIMARY)).until == T0 + 12


async def test_transient_retry_needs_a_fresh_reservation(gw, client, redis_async) -> None:
    await _fill(redis_async, PRIMARY, 39, at=T0)  # one NVIDIA request left this minute
    client.on(PRIMARY, _status(503))

    result = await gw()

    assert client.calls == [PRIMARY[1], SECOND[1]]
    assert [a["outcome"] for a in result["attempts"]] == ["transient", "skipped_rate_limit", "ok"]


async def test_each_call_holds_a_concurrency_slot(gw, client, redis_async, monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[int] = []
    original = client._create

    async def spy(**kwargs: Any) -> Any:
        held.append(await redis_async.zcard(limiter.CONCURRENCY_KEY))
        return await original(**kwargs)

    monkeypatch.setattr(client, "_create", spy)
    client.on(PRIMARY, _status(429))

    await gw()

    assert held == [1, 1]
    assert await redis_async.zcard(limiter.CONCURRENCY_KEY) == 0


async def test_no_free_slot_raises_all_models_unavailable(gw, client, redis_async, monkeypatch) -> None:
    monkeypatch.setenv("LLM_LIMITER_MAX_WAIT_SECONDS", "0")
    get_settings.cache_clear()
    for i in range(4):
        await limiter.acquire_slot(redis_async, f"other-{i}", cap=4, lease_seconds=600, now=T0)

    with pytest.raises(AllModelsUnavailableError) as excinfo:
        await gw()

    assert client.calls == []
    assert excinfo.value.attempts[-1]["outcome"] == "concurrency_timeout"


# --- Mode ---


def _hhmm(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%H:%M UTC")


@pytest.mark.usefixtures("chain_env", "clock")
async def test_mode_transitions_normal_degraded_cache_only_and_back(redis_async, clock) -> None:
    async def report():
        return await gateway.get_llm_mode_report(redis_async)

    assert await report() == gateway.ModeReport(LLMMode.NORMAL, None)

    await gateway.mark_cooldown(redis_async, *PRIMARY, 300, LLMErrorKind.RATE_LIMIT)
    degraded = await report()
    assert degraded.mode is LLMMode.DEGRADED
    assert degraded.degraded_reason == (
        f"primary {_ref(PRIMARY)} cooling down until {_hhmm(T0 + 300)} (rate_limit)"
    )

    await gateway.mark_cooldown(redis_async, *SECOND, 120, LLMErrorKind.TRANSIENT)
    await gateway.mark_unavailable(redis_async, *THIRD, 3600, LLMErrorKind.MODEL_GONE)
    cache_only = await report()
    assert cache_only.mode is LLMMode.CACHE_ONLY
    assert cache_only.degraded_reason == f"no LLM model available; first expected back at {_hhmm(T0 + 120)}"

    clock.now = T0 + 120
    assert (await report()).mode is LLMMode.DEGRADED  # SECOND is back

    clock.now = T0 + 300
    assert await report() == gateway.ModeReport(LLMMode.NORMAL, None)
    assert await gateway.get_llm_mode(redis_async) is LLMMode.NORMAL


@pytest.mark.usefixtures("chain_env", "clock")
async def test_unavailable_primary_reason_includes_the_date_when_not_today(redis_async) -> None:
    await gateway.mark_unavailable(redis_async, *PRIMARY, 86_400, LLMErrorKind.AUTH)

    reason = (await gateway.get_llm_mode_report(redis_async)).degraded_reason

    expected = datetime.fromtimestamp(T0 + 86_400, UTC).strftime("%Y-%m-%d %H:%M UTC")
    assert reason == f"primary {_ref(PRIMARY)} unavailable until {expected} (auth)"


@pytest.mark.usefixtures("paid_primary", "clock")
async def test_paid_primary_over_its_cap_is_degraded(redis_async) -> None:
    await redis_async.set("llm:spend:month:test", "100")

    report = await gateway.get_llm_mode_report(redis_async)

    assert report == gateway.ModeReport(LLMMode.DEGRADED, f"primary {_ref(PAID)} over the monthly spend cap")


@pytest.mark.usefixtures("clock")
async def test_no_configured_model_is_cache_only(redis_async, monkeypatch: pytest.MonkeyPatch) -> None:
    for env_name in KEY_ENV.values():
        monkeypatch.delenv(env_name, raising=False)
    get_settings.cache_clear()

    report = await gateway.get_llm_mode_report(redis_async)

    assert report.mode is LLMMode.CACHE_ONLY
    assert "no LLM model is configured" in (report.degraded_reason or "")


@pytest.mark.usefixtures("chain_env", "clock")
async def test_rate_limit_windows_do_not_change_the_mode(redis_async) -> None:
    await _fill(redis_async, PRIMARY, 40, at=T0)

    assert await gateway.get_llm_mode(redis_async) is LLMMode.NORMAL


# --- State is shared across calls and clients ---


async def test_state_persists_across_calls_and_clients(gw, client, server) -> None:
    client.on(PRIMARY, _status(410))
    await gw()

    other_worker = fakeredis.FakeAsyncRedis(server=server)
    client.calls.clear()
    result = await gateway.complete(other_worker, messages=[], system="s")

    assert client.calls == [SECOND[1]]
    assert result["attempts"][0]["outcome"] == "skipped_unavailable"
    assert (await _state(other_worker, PRIMARY)).status is ModelStatus.UNAVAILABLE

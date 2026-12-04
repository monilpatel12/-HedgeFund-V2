from typing import Any

import fakeredis
import pytest

from app.llm.exceptions import AllModelsUnavailableError, BudgetExceededError, LLMCallError, LLMErrorKind
from app.tasks import analyse_opportunity as ao

T0 = 1_800_000_000.0


def _unavailable(earliest_until: float | None) -> AllModelsUnavailableError:
    return AllModelsUnavailableError([{"provider": "p", "model": "m", "outcome": "rate_limit"}], earliest_until)


# --- _retry_countdown ---


@pytest.mark.parametrize(
    ("earliest_until", "expected"),
    [
        (None, 15),
        (T0 - 10, 15),
        (T0 + 5, 15),
        (T0 + 15, 15),
        (T0 + 40, 40),
        (T0 + 40.2, 41),
        (T0 + 120, 120),
        (T0 + 6 * 3600, 120),
    ],
)
def test_retry_countdown_is_clamped(earliest_until: float | None, expected: int) -> None:
    assert ao._retry_countdown(_unavailable(earliest_until), now=T0) == expected


# --- run_persona_agent ---


class RetryRequestedError(Exception):
    pass


class TaskHarness:
    def __init__(self) -> None:
        self.redis = fakeredis.FakeRedis()
        self.events: list[str] = []
        self.retries: list[tuple[BaseException, int]] = []
        self.graph_error: Exception | None = None

    def run_graph(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        if self.graph_error is not None:
            raise self.graph_error
        return {"persona": "buffett", "verdict": "BUY", "confidence": 70}

    def retry(self, *, exc: BaseException, countdown: int) -> RetryRequestedError:
        self.retries.append((exc, countdown))
        return RetryRequestedError()


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> TaskHarness:
    h = TaskHarness()
    monkeypatch.setattr(ao.redis, "from_url", lambda *_a, **_k: h.redis)
    monkeypatch.setattr(ao, "publish_event", lambda _client, name, _payload: h.events.append(name))
    monkeypatch.setattr(ao, "_run_graph_sync", h.run_graph)
    monkeypatch.setattr(ao.run_persona_agent, "retry", h.retry)
    return h


def _run() -> None:
    ao.run_persona_agent("TEST:2026-12-03", "buffett", {})


def test_success_stores_the_verdict_without_retrying(harness: TaskHarness) -> None:
    _run()

    assert harness.retries == []
    assert harness.redis.hget("verdicts:TEST:2026-12-03", "buffett") is not None
    assert harness.events == ["AGENT_STARTED", "AGENT_COMPLETE"]


def test_all_models_unavailable_is_retried_after_the_earliest_cooldown(
    harness: TaskHarness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ao.time, "time", lambda: T0)
    harness.graph_error = _unavailable(T0 + 42)

    with pytest.raises(RetryRequestedError):
        _run()

    assert harness.retries == [(harness.graph_error, 42)]


def test_all_models_unavailable_without_a_cooldown_retries_after_the_minimum(harness: TaskHarness) -> None:
    harness.graph_error = _unavailable(None)

    with pytest.raises(RetryRequestedError):
        _run()

    assert harness.retries[0][1] == 15


@pytest.mark.parametrize("kind", list(LLMErrorKind))
def test_a_single_llm_call_error_fails_without_retry(harness: TaskHarness, kind: LLMErrorKind) -> None:
    harness.graph_error = LLMCallError("nope", kind=kind)

    with pytest.raises(LLMCallError):
        _run()

    assert harness.retries == []
    assert harness.redis.hget("verdicts:TEST:2026-12-03", "buffett") is None


@pytest.mark.parametrize(
    "error", [BudgetExceededError(1.0, 1.0, 0.005), RuntimeError("bad data")], ids=["budget", "other"],
)
def test_other_errors_fail_without_retry(harness: TaskHarness, error: Exception) -> None:
    harness.graph_error = error

    with pytest.raises(type(error)):
        _run()

    assert harness.retries == []

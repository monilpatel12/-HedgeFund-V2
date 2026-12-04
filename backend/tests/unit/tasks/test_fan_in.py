"""Persona fan-in: timeout with quorum, partial results, failure, and duplicate protection.

Every LLM call is faked (_run_graph_sync), Redis is fakeredis, and the database writes
(opportunity_runs and the committee's records) are captured in memory.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Self

import fakeredis
import pytest

from app.core.config import get_settings
from app.db import engine
from app.db.models import AgentVerdictRecord, CIODecisionRecord
from app.tasks import analyse_opportunity as ao
from tests.factories import make_signal, make_verdict

DETECTED_AT = "2026-12-04T15:30:00+00:00"


def _opportunity(detected_at: str = DETECTED_AT, *signal_types: str, ticker: str = "NVDA") -> dict[str, Any]:
    types = signal_types or ("volume_spike", "price_breakout")
    return {
        "ticker": ticker,
        "composite_score": 0.6,
        "signals": [make_signal(t, 0.6, ticker=ticker) for t in types],
        "detected_at": detected_at,
    }


class FakeSession:
    def __init__(self, store: list[Any]) -> None:
        self.store = store

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def merge(self, record: Any) -> None:
        self.store.append(record)

    def commit(self) -> None:
        pass


@dataclass
class Pipeline:
    redis: fakeredis.FakeRedis = field(default_factory=fakeredis.FakeRedis)
    persona_calls: list[tuple[str, str, dict]] = field(default_factory=list)
    committee_calls: list[str] = field(default_factory=list)
    deadlines: list[tuple[str, float]] = field(default_factory=list)
    events: list[tuple[str, dict]] = field(default_factory=list)
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)  # opportunity_runs, by opportunity_id
    run_keys: set[str] = field(default_factory=set)
    records: list[Any] = field(default_factory=list)
    llm_calls: list[str] = field(default_factory=list)

    # --- fakes ---
    def claim_run(self, _opportunity: dict, opportunity_id: str, key: str) -> bool:
        if key in self.run_keys:
            return False
        self.run_keys.add(key)
        self.runs[opportunity_id] = {"key": key, "status": "running", "missing": [], "reason": None}
        return True

    def finish_run(self, opportunity_id: str, status: str, missing: list[str], reason: str | None = None) -> None:
        self.runs[opportunity_id].update(status=status, missing=missing, reason=reason)

    def run_graph(self, persona_name: str, _data_context: dict, **_route: str) -> dict[str, Any]:
        self.llm_calls.append(persona_name)
        return make_verdict("BUY", 60, persona=persona_name).model_dump()

    # --- driving the pipeline ---
    def fan_out(self, opportunity: dict) -> None:
        ao.fan_out(opportunity)

    def deliver(self, *personas: str) -> None:
        """Run the dispatched persona tasks for these personas (the others never report)."""
        for opportunity_id, persona, context in list(self.persona_calls):
            if persona in personas:
                ao.run_persona_agent(opportunity_id, persona, context)

    def run_pending_committees(self) -> None:
        while self.committee_calls:
            ao.run_committee(self.committee_calls.pop(0))

    def fire_deadline(self) -> None:
        for opportunity_id, _countdown in self.deadlines:
            ao.finalize_fan_in(opportunity_id)

    def cio_records(self) -> list[CIODecisionRecord]:
        return [r for r in self.records if isinstance(r, CIODecisionRecord)]

    def event_names(self) -> list[str]:
        return [name for name, _ in self.events]


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    p = Pipeline()
    monkeypatch.setattr(ao, "sync_client", lambda *_a, **_k: p.redis)
    monkeypatch.setattr(ao, "_restructure_for_partitioner", lambda opp: {"ticker": opp["ticker"]})
    monkeypatch.setattr(ao, "_claim_run", p.claim_run)
    monkeypatch.setattr(ao, "_finish_run", p.finish_run)
    monkeypatch.setattr(ao, "_run_graph_sync", p.run_graph)
    monkeypatch.setattr(ao, "publish_event", lambda _r, name, payload: p.events.append((name, payload)))
    monkeypatch.setattr(ao.run_persona_agent, "delay", lambda *args: p.persona_calls.append(args))
    monkeypatch.setattr(ao.run_committee, "delay", p.committee_calls.append)
    monkeypatch.setattr(
        ao.finalize_fan_in, "apply_async", lambda args, countdown: p.deadlines.append((args[0], countdown)),
    )
    monkeypatch.setattr(engine, "SyncSessionLocal", lambda: FakeSession(p.records))
    return p


OPP_ID = f"NVDA:{DETECTED_AT}"


# --- All verdicts arrive ---


def test_all_verdicts_arrive_runs_one_full_committee(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())

    assert [persona for _, persona, _ in pipeline.persona_calls] == ao.AGENTS
    assert pipeline.deadlines == [(OPP_ID, get_settings().persona_fanin_timeout_seconds)]

    pipeline.deliver(*ao.AGENTS)
    assert pipeline.committee_calls == [OPP_ID]
    pipeline.run_pending_committees()

    [cio] = pipeline.cio_records()
    assert (cio.is_partial, cio.missing_personas) == (False, None)
    assert len([r for r in pipeline.records if isinstance(r, AgentVerdictRecord)]) == ao.AGENT_COUNT
    assert pipeline.runs[OPP_ID]["status"] == "complete"
    decision = dict(pipeline.events)["DECISION_MADE"]
    assert (decision["partial"], decision["missing_personas"]) == (False, [])


def test_deadline_after_a_full_committee_does_nothing(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())
    pipeline.deliver(*ao.AGENTS)
    pipeline.run_pending_committees()

    pipeline.fire_deadline()

    assert pipeline.committee_calls == []
    assert len(pipeline.cio_records()) == 1


# --- One persona times out: partial result ---


def test_one_persona_times_out_gives_a_partial_result(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())
    arrived = [p for p in ao.AGENTS if p != "druckenmiller"]

    pipeline.deliver(*arrived)
    assert pipeline.committee_calls == []  # still waiting for the last persona

    pipeline.fire_deadline()
    pipeline.run_pending_committees()

    [cio] = pipeline.cio_records()
    assert cio.is_partial is True
    assert json.loads(cio.missing_personas) == ["druckenmiller"]
    assert pipeline.runs[OPP_ID]["status"] == "partial"
    assert pipeline.runs[OPP_ID]["missing"] == ["druckenmiller"]
    decision = dict(pipeline.events)["DECISION_MADE"]
    assert (decision["partial"], decision["missing_personas"]) == (True, ["druckenmiller"])


def test_a_late_verdict_does_not_start_a_second_committee(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())
    pipeline.deliver(*ao.AGENTS[:-1])
    pipeline.fire_deadline()
    pipeline.run_pending_committees()

    pipeline.deliver(ao.AGENTS[-1])  # arrives after the partial committee ran

    assert pipeline.committee_calls == []
    assert len(pipeline.cio_records()) == 1


# --- Too few arrive: failed ---


def test_too_few_verdicts_mark_the_run_failed(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())
    pipeline.deliver("buffett", "munger", "ackman")

    pipeline.fire_deadline()
    pipeline.run_pending_committees()

    assert pipeline.cio_records() == []
    run = pipeline.runs[OPP_ID]
    assert run["status"] == "failed"
    assert run["missing"] == ["cohen", "dalio", "soros", "druckenmiller"]
    assert "Only 3 of 7 persona verdicts" in run["reason"]
    assert "quorum is 4" in run["reason"]
    assert pipeline.event_names()[-1] == "ANALYSIS_FAILED"
    assert pipeline.redis.exists(f"verdicts:{OPP_ID}", f"opportunity:{OPP_ID}") == 0


def test_no_verdicts_at_all_fail_without_hanging(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())

    pipeline.fire_deadline()
    pipeline.run_pending_committees()

    assert pipeline.runs[OPP_ID]["status"] == "failed"
    assert "Only 0 of 7" in pipeline.runs[OPP_ID]["reason"]


def test_quorum_comes_from_persona_min_quorum(pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_MIN_QUORUM", "2")
    get_settings.cache_clear()
    pipeline.fan_out(_opportunity())
    pipeline.deliver("buffett", "munger")

    pipeline.fire_deadline()
    pipeline.run_pending_committees()

    assert pipeline.runs[OPP_ID]["status"] == "partial"


def test_a_committee_crash_marks_the_run_failed(pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr("app.analysis.cio.make_cio_decision", boom)
    pipeline.fan_out(_opportunity())
    pipeline.deliver(*ao.AGENTS)

    with pytest.raises(RuntimeError):
        pipeline.run_pending_committees()

    assert pipeline.runs[OPP_ID]["status"] == "failed"
    assert pipeline.runs[OPP_ID]["reason"] == "committee failed: RuntimeError: db down"


# --- Duplicates ---


def test_a_duplicate_opportunity_is_skipped(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())
    # A later scan the same trading day finds the same signals, with new scores.
    again = _opportunity("2026-12-04T19:45:00+00:00")
    again["signals"][0]["score"] = 0.9

    pipeline.fan_out(again)

    assert len(pipeline.persona_calls) == ao.AGENT_COUNT
    assert len(pipeline.deadlines) == 1


def test_a_duplicate_is_skipped_even_after_redis_lost_the_key(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())
    pipeline.redis.flushall()

    pipeline.fan_out(_opportunity("2026-12-04T19:45:00+00:00"))

    assert len(pipeline.persona_calls) == ao.AGENT_COUNT


def test_a_new_signal_type_or_a_new_day_is_a_new_opportunity(pipeline: Pipeline) -> None:
    pipeline.fan_out(_opportunity())
    pipeline.fan_out(_opportunity("2026-12-04T19:45:00+00:00", "volume_spike", "price_breakout", "news_catalyst"))
    pipeline.fan_out(_opportunity("2026-12-05T15:30:00+00:00"))

    assert len(pipeline.persona_calls) == 3 * ao.AGENT_COUNT


def test_a_database_error_releases_the_redis_claim(pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch) -> None:
    def db_down(*_args: object) -> bool:
        raise ConnectionError("db down")

    monkeypatch.setattr(ao, "_claim_run", db_down)

    with pytest.raises(ConnectionError):
        pipeline.fan_out(_opportunity())

    assert pipeline.redis.keys("opp:analysis:*") == []
    assert pipeline.persona_calls == []


# --- Key and quorum ---


def test_idempotency_key_is_ticker_market_day_and_sorted_signal_types() -> None:
    # 03:00 UTC on 5 December is still 4 December in New York.
    opportunity = _opportunity("2026-12-05T03:00:00+00:00", "volume_spike", "price_breakout", "volume_spike")

    assert ao.idempotency_key(opportunity) == "NVDA:2026-12-04:price_breakout+volume_spike"


def test_default_quorum_is_a_majority_of_the_personas() -> None:
    assert ao.min_quorum() == ao.AGENT_COUNT // 2 + 1 == 4


def test_quorum_never_exceeds_the_persona_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_MIN_QUORUM", "50")
    get_settings.cache_clear()

    assert ao.min_quorum() == ao.AGENT_COUNT

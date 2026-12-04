"""Agent fan-out pipeline: BLPOP consumer, fan-out, per-persona tasks, committee trigger.

Architecture:
  consume_queue  -- Long-running Celery task; BLPOP-blocks on opportunity_queue.
  fan_out        -- Dispatches one run_persona_agent task per persona, in parallel.
                   Also stores the full opportunity dict in Redis for run_committee.
  run_persona_agent -- Invokes PERSONA_GRAPH, persists verdict to Redis hash,
                       increments atomic counter, publishes events.
  finalize_fan_in -- Fan-in deadline, scheduled by fan_out PERSONA_FANIN_TIMEOUT_SECONDS ahead.
  run_committee  -- Triggered by the last completing agent (counter == AGENT_COUNT) or by the
                    deadline, whichever claims the committee first. With at least the quorum of
                    verdicts it runs asymmetric scoring → committee aggregation → CIO decision
                    → DB persist → events → Redis cleanup (partial if personas are missing);
                    with fewer it marks the run failed.

No Celery Chord is used. Fan-in is implemented via a Redis HINCRBY counter plus the deadline task;
committee:claim:<opportunity_id> (SET NX) makes sure the committee runs once.

Idempotency: fan_out claims idempotency_key(opportunity) (ticker, trading day, signal types) in
Redis (SET NX with TTL) and in the opportunity_runs table (unique), so the same opportunity is
never analysed twice concurrently or re-analysed the same trading day.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import UTC, date, datetime, timezone
from typing import Any

from app.agents.graph import PERSONA_GRAPH
from app.agents.schemas import AgentVerdict
from app.connectors.macro_connector import MacroConnector
from app.core.config import get_settings
from app.core.redis_client import sync_client
from app.events.publisher import publish_event
from app.llm.exceptions import AllModelsUnavailableError
from app.signals.queue import OPP_QUEUE_KEY
from app.tasks.celery_app import app

logger = logging.getLogger(__name__)

_BLPOP_TIMEOUT_SECONDS = 30

AGENTS = ["buffett", "munger", "ackman", "cohen", "dalio", "soros", "druckenmiller"]
AGENT_COUNT = len(AGENTS)
VERDICT_TTL = 86400  # 24 hours
# An idempotency key holds for longer than one trading day; the next day has a different key anyway.
ANALYSIS_KEY_TTL_SECONDS = 26 * 3600

# ---------------------------------------------------------------------------
# Multi-provider LLM routing configuration
# ---------------------------------------------------------------------------

# Maps each persona to (provider, model) tuple
# provider: "deepseek" or "openrouter"
# model: model string to pass to the provider's API
#
# Zero-cost OpenRouter slugs get retired without notice, and this project has
# already lost three of them: qwen3.6-plus-preview:free, then
# ling-3.0-flash-fin:free (now paid-only), then ling-3.1-flash (returns 429,
# saturated). Both values below are therefore read from the environment, so
# replacing a dead model is a .env edit and a restart rather than a code change
# and an image rebuild.
#
# To route one persona differently, override its entry in PERSONA_MODEL_MAP
# after the comprehension below.
AGENT_PROVIDER = get_settings().agent_provider
AGENT_MODEL = get_settings().agent_model

PERSONA_MODEL_MAP: dict[str, tuple[str, str]] = {
    persona: (AGENT_PROVIDER, AGENT_MODEL) for persona in AGENTS
}

# Default fallback if persona not found in map
DEFAULT_PROVIDER = AGENT_PROVIDER
DEFAULT_MODEL = AGENT_MODEL


def get_persona_model_config(persona_name: str) -> tuple[str, str]:
    """Look up provider and model for a persona.
    
    Returns:
        Tuple of (provider, model). Falls back to deepseek-reasoner if not found.
    """
    if persona_name in PERSONA_MODEL_MAP:
        return PERSONA_MODEL_MAP[persona_name]
    else:
        logger.warning(
            "[AGENT ROUTING WARNING] persona=%s not found in PERSONA_MODEL_MAP, "
            "falling back to deepseek-reasoner",
            persona_name
        )
        return (DEFAULT_PROVIDER, DEFAULT_MODEL)


# ---------------------------------------------------------------------------
# Internal helper
# ---------------------------------------------------------------------------

_RETRY_MIN_SECONDS = 15
_RETRY_MAX_SECONDS = 120


def _retry_countdown(exc: AllModelsUnavailableError, now: float | None = None) -> int:
    """Seconds until the earliest model cooldown ends, clamped to [15, 120]; 15 if none is cooling down."""
    if exc.earliest_until is None:
        return _RETRY_MIN_SECONDS
    remaining = exc.earliest_until - (time.time() if now is None else now)
    return int(min(max(math.ceil(remaining), _RETRY_MIN_SECONDS), _RETRY_MAX_SECONDS))


def _run_graph_sync(
    persona_name: str,
    data_context: dict[str, Any],
    provider: str,
    model: str,
) -> dict[str, Any]:
    """Invoke PERSONA_GRAPH synchronously from a Celery worker thread.

    Celery workers run in a sync context. This helper bridges into async by
    calling asyncio.run(). If an event loop is already running (e.g. during
    tests with nest_asyncio), it patches and retries.

    Args:
        persona_name: One of the persona names in AGENTS.
        data_context: Full persona data context; the persona's data slice
            (app/agents/data_slices.py) is applied when its prompt is rendered.
        provider: LLM provider - "deepseek" or "openrouter".
        model: Model string to use for the LLM call.

    Returns:
        A dict representation of the AgentVerdict (via model_dump()).
    """

    async def _invoke() -> dict[str, Any]:
        result = await PERSONA_GRAPH.ainvoke(
            {
                "persona_name": persona_name,
                "data_context": data_context,
                "provider": provider,
                "model": model,
                "verdict": None,
            }
        )
        return result["verdict"].model_dump()

    try:
        return asyncio.run(_invoke())
    except RuntimeError:
        # Event loop already running (e.g. Jupyter / nest_asyncio test env).
        import nest_asyncio  # type: ignore[import]

        nest_asyncio.apply()
        return asyncio.run(_invoke())


# ---------------------------------------------------------------------------
# Fan-in quorum and idempotency
# ---------------------------------------------------------------------------


def min_quorum() -> int:
    """Fewest verdicts the committee runs on: PERSONA_MIN_QUORUM, or a majority of AGENTS."""
    configured = get_settings().persona_min_quorum
    return min(configured or AGENT_COUNT // 2 + 1, AGENT_COUNT)


def _signal_types(opportunity: dict) -> list[str]:
    return sorted({str(s["signal_type"]) for s in opportunity.get("signals", []) if s.get("signal_type")})


def _trading_day(opportunity: dict) -> date:
    detected = datetime.fromisoformat(str(opportunity["detected_at"]))
    if detected.tzinfo is None:
        detected = detected.replace(tzinfo=UTC)
    return get_settings().market_today(detected)


def idempotency_key(opportunity: dict) -> str:
    """ticker:trading_day:signal types, e.g. "NVDA:2026-12-04:price_breakout+volume_spike".

    The trading day is the date of detected_at in MARKET_TIMEZONE. Scores are left out: the
    scanner re-detects the same signals every few minutes with slightly different scores, and
    that is the same opportunity. A new signal type the same day is a new opportunity.
    """
    signal_types = "+".join(_signal_types(opportunity)) or "none"
    return f"{opportunity['ticker']}:{_trading_day(opportunity).isoformat()}:{signal_types}"


def _claim_run(opportunity: dict, opportunity_id: str, key: str) -> bool:
    """Insert the opportunity_runs row; False if the key (or the opportunity id) is already there."""
    from sqlalchemy.dialects.postgresql import insert

    from app.db.engine import SyncSessionLocal
    from app.db.models import OpportunityRun

    stmt = (
        insert(OpportunityRun)
        .values(
            idempotency_key=key,
            opportunity_id=opportunity_id,
            ticker=opportunity["ticker"],
            trading_day=_trading_day(opportunity),
            signal_types=json.dumps(_signal_types(opportunity)),
            status="running",
        )
        .on_conflict_do_nothing()
        .returning(OpportunityRun.id)
    )
    with SyncSessionLocal() as session:
        inserted = session.execute(stmt).scalar_one_or_none()
        session.commit()
    return inserted is not None


def _finish_run(opportunity_id: str, status: str, missing: list[str], reason: str | None = None) -> None:
    """Record the run's final status: complete, partial or failed."""
    from sqlalchemy import update

    from app.db.engine import SyncSessionLocal
    from app.db.models import OpportunityRun

    with SyncSessionLocal() as session:
        session.execute(
            update(OpportunityRun)
            .where(OpportunityRun.opportunity_id == opportunity_id)
            .values(
                status=status,
                missing_personas=json.dumps(missing) if missing else None,
                reason=reason,
                finished_at=datetime.now(UTC),
            )
        )
        session.commit()


def _claim_committee(r: Any, opportunity_id: str) -> bool:
    """True for the first caller only (last verdict or deadline): that caller starts the committee."""
    return bool(r.set(f"committee:claim:{opportunity_id}", "1", nx=True, ex=VERDICT_TTL))


def _decode(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


# ---------------------------------------------------------------------------
# Celery tasks
# ---------------------------------------------------------------------------


@app.task(
    name="app.tasks.analyse_opportunity.run_persona_agent",
    bind=True,
    max_retries=3,
)
def run_persona_agent(
    self,
    opportunity_id: str,
    persona_name: str,
    data_context: dict,
) -> None:
    """Invoke the LangGraph persona, persist verdict to Redis, increment counter.

    Publishes AGENT_STARTED before invoking the graph and AGENT_COMPLETE after
    persisting the result. When the atomic HINCRBY counter reaches AGENT_COUNT
    (7), this task dispatches run_committee.

    Args:
        opportunity_id: Compound key ``ticker:detected_at``.
        persona_name: One of the configured personas (see AGENTS).
        data_context: Full opportunity payload from Phase 2 queue.
    """
    # Look up provider and model for this persona
    provider, model = get_persona_model_config(persona_name)
    
    r = sync_client()
    try:
        # Extract ticker from compound opportunity_id (ticker:detected_at)
        ticker = opportunity_id.split(":", 1)[0] if ":" in opportunity_id else opportunity_id

        publish_event(
            r,
            "AGENT_STARTED",
            {"opportunity_id": opportunity_id, "persona": persona_name, "ticker": ticker},
        )

        try:
            verdict_dict = _run_graph_sync(
                persona_name, 
                data_context,
                provider=provider,
                model=model,
            )
        except AllModelsUnavailableError as exc:
            countdown = _retry_countdown(exc)
            logger.warning(
                "run_persona_agent for %s/%s: no LLM model available — retrying in %ds",
                opportunity_id,
                persona_name,
                countdown,
            )
            raise self.retry(exc=exc, countdown=countdown)
        except Exception:
            # Every other failure (a single model's error, budget, bad data) is not fixed by waiting.
            logger.exception(
                "run_persona_agent failed for %s/%s — not retrying",
                opportunity_id,
                persona_name,
            )
            raise

        # Persist verdict to Redis hash (key: verdicts:<opportunity_id>)
        r.hset(
            f"verdicts:{opportunity_id}",
            persona_name,
            json.dumps(verdict_dict, default=str),
        )
        r.expire(f"verdicts:{opportunity_id}", VERDICT_TTL)

        # Atomic fan-in counter
        completed = int(r.hincrby(f"verdicts_counter:{opportunity_id}", "count", 1))
        r.expire(f"verdicts_counter:{opportunity_id}", VERDICT_TTL)

        publish_event(
            r,
            "AGENT_COMPLETE",
            {
                "opportunity_id": opportunity_id,
                "persona": persona_name,
                "ticker": ticker,
                "verdict": verdict_dict.get("verdict"),
                "confidence": verdict_dict.get("confidence"),
            },
        )

        logger.info(
            "Agent %s complete for %s — %d/%d agents done",
            persona_name,
            opportunity_id,
            completed,
            AGENT_COUNT,
        )

        if completed >= AGENT_COUNT and _claim_committee(r, opportunity_id):
            logger.info("All agents complete for %s — triggering committee", opportunity_id)
            run_committee.delay(opportunity_id)

    finally:
        r.close()


def _restructure_for_partitioner(opportunity: dict) -> dict:
    """Restructure Phase 2 opportunity dict into data-type keyed format.

    The persona data slices (app/agents/data_slices.py) select from these top-level keys:
    fundamentals, price_action, news, insider_trades, macro_indicators. This function
    queries the DB for real financial data and merges it with signal metadata so
    each agent receives substantive data to analyse.
    """
    from datetime import timedelta

    from sqlalchemy import select

    from app.db.engine import SyncSessionLocal
    from app.db.models import Fundamentals, InsiderTrade, NewsItem, PriceOHLCV

    ticker = opportunity.get("ticker", "")

    # Map signal_type values to partitioner data-type keys
    TYPE_MAP = {
        "volume_spike": "price_action",
        "price_breakout": "price_action",
        "sector_momentum": "price_action",
        "insider_cluster": "insider_trades",
        "news_catalyst": "news",
    }

    categorised: dict[str, list] = {
        "fundamentals": [],
        "price_action": [],
        "news": [],
        "insider_trades": [],
        "macro_indicators": [],
    }

    for signal in opportunity.get("signals", []):
        category = TYPE_MAP.get(signal.get("signal_type", ""), "price_action")
        categorised[category].append(signal)

    # ------------------------------------------------------------------
    # Enrich with real DB data so agents have substance to analyse
    # ------------------------------------------------------------------
    now = datetime.now(timezone.utc)

    with SyncSessionLocal() as session:
        # Fundamentals — latest row
        fund_row = session.execute(
            select(Fundamentals)
            .where(Fundamentals.ticker == ticker)
            .order_by(Fundamentals.timestamp.desc())
            .limit(1)
        ).scalars().first()

        if fund_row:
            categorised["fundamentals"].append({
                "pe_ratio": float(fund_row.pe_ratio) if fund_row.pe_ratio else None,
                "revenue": float(fund_row.revenue) if fund_row.revenue else None,
                "net_income": float(fund_row.net_income) if fund_row.net_income else None,
                "eps": float(fund_row.eps) if fund_row.eps else None,
                "debt_to_equity": float(fund_row.debt_to_equity) if fund_row.debt_to_equity else None,
                "free_cash_flow": float(fund_row.free_cash_flow) if fund_row.free_cash_flow else None,
                "market_cap": float(fund_row.market_cap) if fund_row.market_cap else None,
            })

        # Price action — last 20 days
        price_rows = session.execute(
            select(PriceOHLCV)
            .where(PriceOHLCV.ticker == ticker)
            .where(PriceOHLCV.timestamp >= now - timedelta(days=30))
            .order_by(PriceOHLCV.timestamp.desc())
            .limit(20)
        ).scalars().all()

        for p in price_rows:
            categorised["price_action"].append({
                "date": p.timestamp.isoformat(),
                "open": float(p.open) if p.open else None,
                "high": float(p.high) if p.high else None,
                "low": float(p.low) if p.low else None,
                "close": float(p.close) if p.close else None,
                "volume": p.volume,
            })

        # News — last 7 days
        news_rows = session.execute(
            select(NewsItem)
            .where(NewsItem.ticker == ticker)
            .where(NewsItem.timestamp >= now - timedelta(days=7))
            .order_by(NewsItem.timestamp.desc())
            .limit(10)
        ).scalars().all()

        for n in news_rows:
            categorised["news"].append({
                "headline": n.headline,
                "summary": n.summary,
                "published": n.timestamp.isoformat(),
            })

        # Insider trades — last 90 days
        insider_rows = session.execute(
            select(InsiderTrade)
            .where(InsiderTrade.ticker == ticker)
            .where(InsiderTrade.timestamp >= now - timedelta(days=90))
            .order_by(InsiderTrade.timestamp.desc())
            .limit(20)
        ).scalars().all()

        for i in insider_rows:
            categorised["insider_trades"].append({
                "insider_name": i.insider_name,
                "trade_type": i.trade_type,
                "shares": i.shares,
                "value": float(i.trade_value) if i.trade_value else None,
                "date": i.timestamp.isoformat(),
            })

    # ------------------------------------------------------------------
    # Macro indicators — fetched from Redis cache (populated by ingest_macro task)
    # Provides VIX, treasury yields, yield curve, S&P 500 change, DXY, crude oil
    # Critical data for Soros and Druckenmiller personas
    # ------------------------------------------------------------------
    r = sync_client()
    try:
        macro_connector = MacroConnector(r)
        macro_indicators = macro_connector.get_indicators()
        
        # Enrich with sector momentum signals from this specific opportunity
        macro_indicators["sector_momentum_signals"] = [
            s for s in opportunity.get("signals", [])
            if s.get("signal_type") == "sector_momentum"
        ]
        
        categorised["macro_indicators"].append(macro_indicators)
        
        logger.debug(
            "Macro indicators for %s: VIX=%.1f (%s), yield_spread=%.2f",
            ticker,
            macro_indicators.get("vix") or 0,
            macro_indicators.get("fear_level", "unknown"),
            macro_indicators.get("yield_curve_spread") or 0,
        )
    except Exception as exc:
        logger.warning("Failed to fetch macro indicators: %s — using fallback", exc)
        # Fallback: provide minimal data if Redis/connector fails
        categorised["macro_indicators"].append({
            "vix": None,
            "fear_level": "unknown",
            "yield_curve_spread": None,
            "yield_curve_state": "unknown",
            "sp500_daily_change_pct": None,
            "usd_index_dxy": None,
            "crude_oil_price": None,
            "sector_momentum_signals": [
                s for s in opportunity.get("signals", [])
                if s.get("signal_type") == "sector_momentum"
            ],
            "note": "Macro data unavailable — cache miss or fetch failure",
        })
    finally:
        r.close()

    return {
        **categorised,
        "ticker": ticker,
        "composite_score": opportunity.get("composite_score"),
        "detected_at": opportunity.get("detected_at"),
    }


@app.task(
    name="app.tasks.analyse_opportunity.fan_out",
    bind=True,
)
def fan_out(self, opportunity: dict) -> None:
    """Dispatch one run_persona_agent task per persona in parallel.

    Builds the compound opportunity_id from ticker and detected_at, then
    dispatches AGENT_COUNT (7) tasks — one for each persona in AGENTS:
    buffett, munger, ackman, cohen, dalio, soros, druckenmiller.

    Args:
        opportunity: Opportunity dict enqueued by Phase 2 scanner.
    """
    opportunity_id = f"{opportunity['ticker']}:{opportunity['detected_at']}"
    key = idempotency_key(opportunity)

    r = sync_client()
    try:
        # Idempotency: Redis first (fast, atomic), then the unique row in opportunity_runs
        # (survives a Redis flush). Either one already holding the key means a duplicate.
        if not r.set(f"opp:analysis:{key}", opportunity_id, nx=True, ex=ANALYSIS_KEY_TTL_SECONDS):
            logger.info("Duplicate opportunity %s (key %s) — already analysed today or in progress; skipped",
                        opportunity_id, key)
            return
        try:
            claimed = _claim_run(opportunity, opportunity_id, key)
        except Exception:
            r.delete(f"opp:analysis:{key}")  # let a later scan retry once the database is back
            raise
        if not claimed:
            logger.info("Duplicate opportunity %s (key %s) — already recorded in opportunity_runs; skipped",
                        opportunity_id, key)
            return

        try:
            # Restructure into data-type keyed format; each persona's data slice is applied
            # when its prompt is rendered (information asymmetry, AGNT-07).
            data_context = _restructure_for_partitioner(opportunity)

            logger.info("Fanning out to %d agents for %s (key %s)", AGENT_COUNT, opportunity_id, key)

            # Store full opportunity in Redis so run_committee can load it without
            # re-deserialising from the queue or relying on task arguments.
            r.set(
                f"opportunity:{opportunity_id}",
                json.dumps(opportunity, default=str),
                ex=VERDICT_TTL,
            )

            for persona in AGENTS:
                run_persona_agent.delay(opportunity_id, persona, data_context)

            # Fan-in deadline: the committee decides on what has arrived by then, so it never hangs.
            finalize_fan_in.apply_async((opportunity_id,), countdown=get_settings().persona_fanin_timeout_seconds)
        except Exception as exc:
            _finish_run(opportunity_id, "failed", [], f"fan-out failed: {type(exc).__name__}: {exc}")
            raise
    finally:
        r.close()


@app.task(
    name="app.tasks.analyse_opportunity.finalize_fan_in",
    bind=True,
)
def finalize_fan_in(self, opportunity_id: str) -> None:
    """Fan-in deadline: start the committee on the verdicts received so far.

    Does nothing if every persona already reported (the last one claimed the committee).
    run_committee then decides: at least the quorum runs a partial committee, fewer fails the run.
    """
    r = sync_client()
    try:
        if not _claim_committee(r, opportunity_id):
            return
        received = len(r.hkeys(f"verdicts:{opportunity_id}"))
        logger.warning(
            "Fan-in deadline for %s after %gs: %d/%d verdicts received — starting committee",
            opportunity_id,
            get_settings().persona_fanin_timeout_seconds,
            received,
            AGENT_COUNT,
        )
        run_committee.delay(opportunity_id)
    finally:
        r.close()


@app.task(
    name="app.tasks.analyse_opportunity.consume_queue",
    bind=True,
)
def consume_queue(self) -> None:
    """Long-running BLPOP consumer for the opportunity queue.

    Blocks on OPP_QUEUE_KEY with a 30-second timeout, looping forever.
    On each dequeue, dispatches fan_out. Designed to run as a dedicated
    Celery worker (celery -A app.tasks.celery_app worker --queues default).
    """
    r = sync_client(max_block_seconds=_BLPOP_TIMEOUT_SECONDS)
    logger.info("consume_queue started — listening on %s", OPP_QUEUE_KEY)

    while True:
        result = r.blpop(OPP_QUEUE_KEY, timeout=_BLPOP_TIMEOUT_SECONDS)
        if result is None:
            # Timeout — loop back and keep listening
            continue

        _, raw = result
        opportunity = json.loads(raw)
        logger.info(
            "Dequeued opportunity: %s (detected_at=%s)",
            opportunity.get("ticker"),
            opportunity.get("detected_at"),
        )
        fan_out.delay(opportunity)


@app.task(
    name="app.tasks.analyse_opportunity.run_committee",
    bind=True,
)
def run_committee(self, opportunity_id: str) -> None:
    """Aggregate the persona verdicts received and produce a CIO decision.

    With fewer than min_quorum() verdicts the run is marked failed (opportunity_runs) and an
    ANALYSIS_FAILED event is published instead. With fewer than AGENT_COUNT the result is
    partial: cio_decisions.is_partial and missing_personas record it.

    Full pipeline (Plan 03-03):
    1. Load verdicts from Redis hash.
    2. Parse into AgentVerdict objects.
    3. Variance check — log warning if agents converged (low variance), but
       continue: convergence does not block analysis.
    4. Load opportunity dict from Redis (stored by fan_out).
    5. evaluate_asymmetric() — 10X asymmetric bet scoring.
    6. aggregate_committee() — context-weighted conviction + regime detection.
    7. Publish COMMITTEE_COMPLETE event.
    8. make_cio_decision() — deterministic CIO decision.
    9. Publish DECISION_MADE event.
    10. Persist AgentVerdictRecord rows and CIODecisionRecord to DB via sync
        SQLAlchemy session.
    11. Clean up Redis keys.

    Args:
        opportunity_id: Compound key ``ticker:detected_at``.
    """
    r = sync_client()
    try:
        _run_committee(r, opportunity_id)
    except Exception as exc:
        _finish_run(opportunity_id, "failed", [], f"committee failed: {type(exc).__name__}: {exc}")
        raise
    finally:
        r.close()


def _run_committee(r: Any, opportunity_id: str) -> None:
    from app.analysis.asymmetric import evaluate_asymmetric
    from app.analysis.cio import make_cio_decision
    from app.analysis.committee import aggregate_committee
    from app.analysis.variance import compute_variance_score, is_committee_valid
    from app.db.engine import SyncSessionLocal
    from app.db.models import AgentVerdictRecord, CIODecisionRecord

    # ------------------------------------------------------------------
    # 1 & 2. Load and parse verdicts; check the quorum
    # ------------------------------------------------------------------
    raw_verdicts = {_decode(k): v for k, v in r.hgetall(f"verdicts:{opportunity_id}").items()}
    missing = [p for p in AGENTS if p not in raw_verdicts]
    quorum = min_quorum()
    if len(raw_verdicts) < quorum:
        reason = (
            f"Only {len(raw_verdicts)} of {AGENT_COUNT} persona verdicts arrived within the fan-in "
            f"timeout ({get_settings().persona_fanin_timeout_seconds:g}s); quorum is {quorum}. "
            f"Missing: {', '.join(missing)}."
        )
        logger.error("Analysis failed for %s — %s", opportunity_id, reason)
        _finish_run(opportunity_id, "failed", missing, reason)
        publish_event(r, "ANALYSIS_FAILED", {"opportunity_id": opportunity_id, "reason": reason,
                                             "missing_personas": missing})
        r.delete(
            f"verdicts:{opportunity_id}",
            f"verdicts_counter:{opportunity_id}",
            f"opportunity:{opportunity_id}",
        )
        return
    if missing:
        logger.warning("Partial committee for %s: %d/%d verdicts, missing %s",
                       opportunity_id, len(raw_verdicts), AGENT_COUNT, ", ".join(missing))

    verdicts = [
        AgentVerdict(**json.loads(v)) for v in raw_verdicts.values()
    ]

    # ------------------------------------------------------------------
    # 3. Variance check (warn only — do not block)
    # ------------------------------------------------------------------
    variance = compute_variance_score(verdicts)
    valid = is_committee_valid(verdicts)

    logger.info(
        "Committee for %s — variance=%.2f valid=%s agents=%d",
        opportunity_id,
        variance,
        valid,
        len(verdicts),
    )

    if not valid:
        logger.warning(
            "Low variance detected for %s (%.2f) — agents may have converged "
            "sycophantically; proceeding with analysis",
            opportunity_id,
            variance,
        )

    # ------------------------------------------------------------------
    # 4. Load opportunity from Redis
    # ------------------------------------------------------------------
    raw_opportunity = r.get(f"opportunity:{opportunity_id}")
    if raw_opportunity:
        opportunity = json.loads(raw_opportunity)
    else:
        # Graceful degradation — reconstruct minimal dict from opportunity_id
        logger.warning(
            "Opportunity dict not found in Redis for %s — using minimal stub",
            opportunity_id,
        )
        ticker, detected_at = opportunity_id.split(":", 1) if ":" in opportunity_id else (opportunity_id, "")
        opportunity = {"ticker": ticker, "detected_at": detected_at}

    # ------------------------------------------------------------------
    # 5. Asymmetric scoring
    # ------------------------------------------------------------------
    asymmetric_result = evaluate_asymmetric(verdicts, opportunity)

    # ------------------------------------------------------------------
    # 6. Committee aggregation
    # ------------------------------------------------------------------
    report = aggregate_committee(opportunity_id, verdicts, opportunity, asymmetric_result)

    # ------------------------------------------------------------------
    # 7. Publish COMMITTEE_COMPLETE
    # ------------------------------------------------------------------
    publish_event(
        r,
        "COMMITTEE_COMPLETE",
        {
            "opportunity_id": opportunity_id,
            "consensus": report.consensus,
            "weighted_conviction": report.weighted_conviction,
            "asymmetric_flag": report.asymmetric_flag,
            "dissent_agents": report.dissent_agents,
        },
    )

    # ------------------------------------------------------------------
    # 8. CIO decision
    # ------------------------------------------------------------------
    decision = make_cio_decision(report)

    # ------------------------------------------------------------------
    # 9. Publish DECISION_MADE
    # ------------------------------------------------------------------
    # Extract ticker from compound opportunity_id (ticker:detected_at)
    ticker = opportunity_id.split(":", 1)[0] if ":" in opportunity_id else opportunity_id

    publish_event(
        r,
        "DECISION_MADE",
        {
            "opportunity_id": opportunity_id,
            "ticker": ticker,
            "decision": {
                "final_verdict": decision.final_verdict,
                "conviction_score": decision.conviction_score,
                "suggested_allocation_pct": decision.suggested_allocation_pct,
                "risk_rating": decision.risk_rating,
                "time_horizon": decision.time_horizon,
                "key_catalysts": decision.key_catalysts,
                "kill_conditions": decision.kill_conditions,
            },
            "verdicts": [v.model_dump() for v in verdicts],
            "partial": bool(missing),
            "missing_personas": missing,
        },
    )

    # ------------------------------------------------------------------
    # 10. Persist to DB via sync session
    # ------------------------------------------------------------------
    now = datetime.now(timezone.utc)

    with SyncSessionLocal() as session:
        # One AgentVerdictRecord row per persona
        for v in verdicts:
            record = AgentVerdictRecord(
                analysed_at=now,
                opportunity_id=opportunity_id,
                persona=v.persona,
                verdict=v.verdict,
                confidence=v.confidence,
                verdict_json=json.dumps(v.model_dump(), default=str),
            )
            session.merge(record)

        # One CIODecisionRecord row per opportunity
        cio_record = CIODecisionRecord(
            decided_at=now,
            opportunity_id=opportunity_id,
            conviction_score=decision.conviction_score,
            suggested_allocation_pct=decision.suggested_allocation_pct,
            final_verdict=decision.final_verdict,
            decision_json=json.dumps(decision.model_dump(), default=str),
            is_partial=bool(missing),
            missing_personas=json.dumps(missing) if missing else None,
        )
        session.merge(cio_record)
        session.commit()

    _finish_run(opportunity_id, "partial" if missing else "complete", missing)

    logger.info(
        "Committee pipeline complete for %s — verdict=%s conviction=%d partial=%s",
        opportunity_id,
        decision.final_verdict,
        decision.conviction_score,
        bool(missing),
    )

    # ------------------------------------------------------------------
    # 11. Clean up Redis keys (committee:claim stays until its TTL, so a late
    #     verdict cannot start a second committee)
    # ------------------------------------------------------------------
    r.delete(
        f"verdicts:{opportunity_id}",
        f"verdicts_counter:{opportunity_id}",
        f"opportunity:{opportunity_id}",
    )

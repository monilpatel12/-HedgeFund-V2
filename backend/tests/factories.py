"""Builders for test inputs.

Persona names default to neutral labels ("persona_1", ...) so that tests outside
tests/unit/analysis/test_committee_persona_set.py do not depend on the persona set.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import insert
from sqlalchemy.orm import Session

from app.agents.schemas import AgentVerdict, CommitteeReport
from app.db.models import Base

OPPORTUNITY_ID = "TEST:2026-01-02T15:30:00+00:00"


def make_signal(signal_type: str, score: float, ticker: str = "TEST") -> dict[str, Any]:
    return {"signal_type": signal_type, "ticker": ticker, "score": score, "detail": {}}


def make_verdict(
    verdict: str = "BUY",
    confidence: int = 50,
    *,
    persona: str = "persona_1",
    risks: list[str] | None = None,
    upside_scenario: str = "",
    time_horizon: str = "6-12 months",
) -> AgentVerdict:
    return AgentVerdict(
        persona=persona,
        verdict=verdict,  # type: ignore[arg-type]
        confidence=confidence,
        rationale="test rationale",
        key_metrics_used=[],
        risks=risks or [],
        upside_scenario=upside_scenario,
        time_horizon=time_horizon,
        data_gaps=[],
    )


def make_verdicts(*votes: tuple[str, int]) -> list[AgentVerdict]:
    """One verdict per (verdict, confidence) pair, with personas persona_1, persona_2, ..."""
    return [
        make_verdict(verdict, confidence, persona=f"persona_{i}")
        for i, (verdict, confidence) in enumerate(votes, start=1)
    ]


def make_report(
    *,
    consensus: str = "BUY",
    weighted_conviction: float = 50.0,
    variance_score: float = 10.0,
    asymmetric_flag: bool = False,
    verdicts: list[AgentVerdict] | None = None,
) -> CommitteeReport:
    return CommitteeReport(
        opportunity_id=OPPORTUNITY_ID,
        verdicts=verdicts or [],
        consensus=consensus,  # type: ignore[arg-type]
        dissent_agents=[],
        variance_score=variance_score,
        weighted_conviction=weighted_conviction,
        asymmetric_flag=asymmetric_flag,
    )


def make_asymmetric_result(
    *, is_asymmetric: bool = False, catalyst_justification: str | None = None
) -> dict[str, Any]:
    return {"is_asymmetric": is_asymmetric, "catalyst_justification": catalyst_justification}


# --- Database rows (tests/db) ---


def insert_rows(session: Session, model: type[Base], rows: Sequence[dict[str, Any]]) -> None:
    if rows:
        session.execute(insert(model), list(rows))


def price_rows(
    ticker: str,
    end: datetime,
    *,
    closes: Sequence[float | str] | None = None,
    volumes: Sequence[int] | None = None,
    step: timedelta = timedelta(days=1),
) -> list[dict[str, Any]]:
    """Daily price_ohlcv rows, oldest first, with the last row at ``end``."""
    count = len(closes) if closes is not None else len(volumes or [])
    return [
        {
            "timestamp": end - step * (count - 1 - i),
            "ticker": ticker,
            "close": Decimal(str(closes[i])) if closes is not None else Decimal(100),
            "volume": volumes[i] if volumes is not None else 1_000_000,
            "source": "test",
        }
        for i in range(count)
    ]


def insider_row(
    ticker: str,
    timestamp: datetime,
    insider_name: str | None,
    *,
    trade_type: str = "buy",
    shares: int = 1_000,
) -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "ticker": ticker,
        "insider_name": insider_name,
        "trade_type": trade_type,
        "shares": shares,
        "source": "test",
    }


def news_row(ticker: str, timestamp: datetime, headline: str | None, *, summary: str | None = None) -> dict[str, Any]:
    return {"timestamp": timestamp, "ticker": ticker, "headline": headline, "summary": summary, "source": "test"}

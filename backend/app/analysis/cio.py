"""CIO deterministic decision engine.

Translates a CommitteeReport into a CIODecision using pure deterministic rules —
no LLM call, no randomness. The output drives the Phase 4 portfolio manager.

Decision rules:
- conviction_score = weighted_conviction rounded half up (79.5 → 80, 64.5 → 65), clamped to
  0..100. weighted_conviction is direction-aware (committee.net_bullish_conviction).
- allocation tiers, compared on the integer conviction_score:
  >=80 → 8%, >=65 → 5%, >=50 → 3%, >=35 → 1.5%, else 0%
  (asymmetric_flag applies a 1.5x multiplier, capped at 10%)
- risk_rating from variance_score against the CIO_RISK_* cutoffs in config (defaults: >25 VERY_HIGH,
  >15 HIGH, >8 MEDIUM, else LOW)
- time_horizon = most common agent time_horizon; a tie goes to the one seen first
- key_catalysts = unique upside_scenario strings from BUY verdicts (up to 5)
- kill_conditions = risks from lower-confidence agents (up to 5)
- final_verdict:
    WAIT consensus → WAIT (with 0% allocation — timing unclear)
    BUY + conviction >= 40 → INVEST
    BUY (any conviction) → MONITOR
    SPLIT + conviction >= 40 → MONITOR
    HOLD → MONITOR
    PASS → PASS (a committee that agrees on PASS never gives MONITOR)
    anything else (SPLIT below 40) → PASS
"""

from __future__ import annotations

import logging
import statistics
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING

from app.agents.schemas import CIODecision, CommitteeReport
from app.core.config import get_settings

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


def conviction_score(weighted_conviction: float) -> int:
    """weighted_conviction rounded half up to an integer and clamped to 0..100.

    Rounds the decimal value as written (Decimal of the float's repr), so 64.5 is 65 and 34.5 is
    35, unlike round(), which rounds halves to the even integer.
    """
    rounded = int(Decimal(repr(weighted_conviction)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return min(100, max(0, rounded))


def make_cio_decision(report: CommitteeReport) -> CIODecision:
    """Derive a CIODecision from a CommitteeReport using deterministic rules.

    Args:
        report: Aggregated CommitteeReport from aggregate_committee().

    Returns:
        CIODecision with all fields populated.
    """
    conviction = conviction_score(report.weighted_conviction)

    # -----------------------------------------------------------------
    # Allocation tier
    # -----------------------------------------------------------------
    if conviction >= 80:
        base_allocation = 8.0
    elif conviction >= 65:
        base_allocation = 5.0
    elif conviction >= 50:
        base_allocation = 3.0
    elif conviction >= 35:
        base_allocation = 1.5
    else:
        base_allocation = 0.0

    if report.asymmetric_flag:
        suggested_allocation = min(base_allocation * 1.5, 10.0)
    else:
        suggested_allocation = base_allocation

    # -----------------------------------------------------------------
    # Risk rating from variance
    # -----------------------------------------------------------------
    settings = get_settings()
    variance = report.variance_score
    if variance > settings.cio_risk_very_high_above:
        risk_rating = "VERY_HIGH"
    elif variance > settings.cio_risk_high_above:
        risk_rating = "HIGH"
    elif variance > settings.cio_risk_medium_above:
        risk_rating = "MEDIUM"
    else:
        risk_rating = "LOW"

    # -----------------------------------------------------------------
    # Time horizon: mode of agent time_horizon values. statistics.mode returns the first mode
    # seen when several tie, and the list is never empty here.
    # -----------------------------------------------------------------
    horizons = [v.time_horizon for v in report.verdicts if v.time_horizon]
    time_horizon = statistics.mode(horizons) if horizons else "unknown"

    # -----------------------------------------------------------------
    # Key catalysts: unique upside scenarios from BUY verdicts (up to 5)
    # -----------------------------------------------------------------
    key_catalysts: list[str] = []
    seen_catalysts: set[str] = set()
    for v in report.verdicts:
        if v.verdict == "BUY" and v.upside_scenario:
            if v.upside_scenario not in seen_catalysts:
                seen_catalysts.add(v.upside_scenario)
                key_catalysts.append(v.upside_scenario)
                if len(key_catalysts) >= 5:
                    break

    # -----------------------------------------------------------------
    # Kill conditions: risks from lower-confidence agents (up to 5)
    # Sorted ascending by confidence so lowest-conviction risks come first.
    # -----------------------------------------------------------------
    sorted_by_conf = sorted(report.verdicts, key=lambda v: v.confidence)
    kill_conditions: list[str] = []
    seen_kills: set[str] = set()
    for v in sorted_by_conf:
        for risk in v.risks:
            if risk not in seen_kills:
                seen_kills.add(risk)
                kill_conditions.append(risk)
                if len(kill_conditions) >= 5:
                    break
        if len(kill_conditions) >= 5:
            break

    # -----------------------------------------------------------------
    # Final verdict
    # -----------------------------------------------------------------
    consensus = report.consensus

    # WAIT consensus (a majority of the verdicts say timing is unclear) gives WAIT.
    if consensus == "WAIT":
        final_verdict = "WAIT"
        # Override allocation to 0 for WAIT — no position until timing clarifies
        suggested_allocation = 0.0
    elif consensus == "BUY" and conviction >= 40:
        final_verdict = "INVEST"
    elif consensus == "BUY":
        final_verdict = "MONITOR"
    elif consensus == "SPLIT" and conviction >= 40:
        final_verdict = "MONITOR"
    elif consensus == "HOLD":
        final_verdict = "MONITOR"
    else:
        # PASS consensus, or SPLIT below 40.
        final_verdict = "PASS"

    decision = CIODecision(
        opportunity_id=report.opportunity_id,
        conviction_score=conviction,
        suggested_allocation_pct=round(suggested_allocation, 2),
        time_horizon=time_horizon,
        risk_rating=risk_rating,  # type: ignore[arg-type]
        key_catalysts=key_catalysts,
        kill_conditions=kill_conditions,
        final_verdict=final_verdict,  # type: ignore[arg-type]
    )

    logger.info(
        "CIO decision for %s — verdict=%s conviction=%d allocation=%.1f%% "
        "risk=%s horizon=%s",
        report.opportunity_id,
        final_verdict,
        conviction,
        suggested_allocation,
        risk_rating,
        time_horizon,
    )
    return decision

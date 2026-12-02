"""Committee aggregation with context-weighted voting and regime detection.

The committee aggregates all persona verdicts into a single CommitteeReport by:
1. Detecting the market regime (macro / fundamental / momentum / chaos / default).
2. Applying regime-specific influence weights to each persona's conviction.
3. Computing a weighted conviction score.
4. Determining consensus and dissent.
5. Handling WAIT verdicts: if 2+ agents say WAIT, consensus = WAIT.

Regime weights implement the following principles:
- Macro regime (e.g. crisis, rate shocks): Dalio (1.5) > Soros (1.4) > Druckenmiller (1.3) 
  > Cohen (1.0) > Ackman (0.9) > Munger (0.8) > Buffett (0.7)
- Fundamental regime (earnings, value plays): Buffett (1.5) > Munger (1.4)
  > Ackman (1.2) > Dalio (0.9) > Druckenmiller (0.8) > Cohen (0.8) > Soros (0.7)
- Momentum regime (trend, breakout): Cohen (1.5) > Dalio (1.2) > Druckenmiller (1.1)
  > Soros (1.0) > Ackman (1.0) > Munger (0.8) > Buffett (0.7)
- Chaos regime (geopolitical, war, crisis): Soros (1.6) > Druckenmiller (1.5) > Dalio (1.3)
  > Cohen (0.9) > Ackman (0.8) > Munger (0.7) > Buffett (0.6)
- Default (mixed signals): all weights equal at 1.0
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.agents.schemas import AgentVerdict, CommitteeReport
from app.analysis.variance import compute_variance_score

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Regime-based influence weights
# ---------------------------------------------------------------------------

REGIME_WEIGHTS: dict[str, dict[str, float]] = {
    "macro": {
        "buffett": 0.7,
        "munger": 0.8,
        "ackman": 0.9,
        "cohen": 1.0,
        "dalio": 1.5,
        "soros": 1.4,
        "druckenmiller": 1.3,
    },
    "fundamental": {
        "buffett": 1.5,
        "munger": 1.4,
        "ackman": 1.2,
        "cohen": 0.8,
        "dalio": 0.9,
        "soros": 0.7,
        "druckenmiller": 0.8,
    },
    "momentum": {
        "buffett": 0.7,
        "munger": 0.8,
        "ackman": 1.0,
        "cohen": 1.5,
        "dalio": 1.2,
        "soros": 1.0,
        "druckenmiller": 1.1,
    },
    "chaos": {
        "buffett": 0.6,
        "munger": 0.7,
        "ackman": 0.8,
        "cohen": 0.9,
        "dalio": 1.3,
        "soros": 1.6,
        "druckenmiller": 1.5,
    },
    "default": {
        "buffett": 1.0,
        "munger": 1.0,
        "ackman": 1.0,
        "cohen": 1.0,
        "dalio": 1.0,
        "soros": 1.0,
        "druckenmiller": 1.0,
    },
}


# ---------------------------------------------------------------------------
# Regime detection
# ---------------------------------------------------------------------------


def detect_regime(opportunity: dict) -> str:
    """Infer the dominant market regime from the opportunity's signal composition.

    Regime is inferred heuristically from signal_types present in the opportunity:
    - "chaos" if chaos-related signals are present (geopolitical, crisis, war,
      sanctions, contagion, black_swan)
    - "macro" if macro-related signals are present (yield_curve, credit_spread,
      macro_divergence, liquidity_trap, sector_rotation)
    - "fundamental" if fundamental signals dominate (earnings_quality,
      insider_buying, fundamental_value, free_cash_flow)
    - "momentum" if momentum/technical signals dominate (momentum_breakout,
      price_momentum, volume_spike, relative_strength)
    - "default" if signals are mixed or unrecognised

    Args:
        opportunity: Opportunity dict from Phase 2 queue.

    Returns:
        One of "chaos", "macro", "fundamental", "momentum", "default".
    """
    signal_types: list[str] = []

    # Extract signal types from various opportunity shapes
    if isinstance(opportunity.get("signals"), list):
        for sig in opportunity["signals"]:
            if isinstance(sig, dict):
                st = sig.get("signal_type", "")
                if st:
                    signal_types.append(st.lower())
            elif isinstance(sig, str):
                signal_types.append(sig.lower())

    # Also check a top-level signal_type key (single-signal opportunities)
    if opportunity.get("signal_type"):
        signal_types.append(str(opportunity["signal_type"]).lower())

    # Check news headlines for chaos keywords
    news_headlines = ""
    if isinstance(opportunity.get("news"), list):
        for n in opportunity["news"]:
            if isinstance(n, dict):
                news_headlines += " " + n.get("headline", "").lower()

    chaos_keywords = {
        "geopolitical", "crisis", "war", "sanctions", "contagion",
        "black_swan", "panic", "crash", "collapse", "tariff", "trade_war",
    }
    macro_keywords = {
        "yield_curve", "credit_spread", "macro_divergence",
        "liquidity_trap", "sector_rotation", "sector_momentum", "macro",
    }
    fundamental_keywords = {
        "earnings_quality", "insider_buying", "insider_cluster",
        "fundamental_value", "free_cash_flow", "news_catalyst",
        "value", "fundamental",
    }
    momentum_keywords = {
        "momentum_breakout", "price_momentum", "volume_spike",
        "relative_strength", "price_breakout", "momentum", "breakout",
    }

    # Check for chaos in both signals and news
    chaos_count = sum(1 for s in signal_types if s in chaos_keywords)
    chaos_count += sum(1 for kw in chaos_keywords if kw in news_headlines)
    
    macro_count = sum(1 for s in signal_types if s in macro_keywords)
    fundamental_count = sum(1 for s in signal_types if s in fundamental_keywords)
    momentum_count = sum(1 for s in signal_types if s in momentum_keywords)

    counts = {
        "chaos": chaos_count,
        "macro": macro_count,
        "fundamental": fundamental_count,
        "momentum": momentum_count,
    }
    dominant = max(counts, key=lambda k: counts[k])

    if counts[dominant] == 0:
        regime = "default"
    else:
        regime = dominant

    logger.info(
        "Regime detected: %s (chaos=%d macro=%d fundamental=%d momentum=%d signals=%s)",
        regime,
        chaos_count,
        macro_count,
        fundamental_count,
        momentum_count,
        signal_types,
    )
    return regime


# ---------------------------------------------------------------------------
# Committee aggregation
# ---------------------------------------------------------------------------


def aggregate_committee(
    opportunity_id: str,
    verdicts: list[AgentVerdict],
    opportunity: dict,
    asymmetric_result: dict,
) -> CommitteeReport:
    """Aggregate all persona verdicts into a CommitteeReport.

    Steps:
    1. Detect regime from opportunity signals.
    2. Map each verdict to its regime-adjusted weight.
    3. Compute weighted conviction: sum(confidence * weight) / sum(weights).
    4. Tally BUY/HOLD/PASS/WAIT votes to determine consensus.
    5. WAIT handling: if 2+ agents vote WAIT, consensus = WAIT.
    6. Identify dissenting agents (those not on the plurality side).
    7. Compute variance score.
    8. Attach asymmetric scoring result.

    Conviction is normalised to 0–100 float.

    Consensus rules:
    - WAIT: >= 2 WAIT votes (macro uncertainty takes precedence)
    - BUY: >= 4 BUY votes (majority of 7)
    - PASS: >= 4 PASS votes
    - HOLD: >= 4 HOLD votes
    - SPLIT: no single verdict has >= 4 votes (and < 2 WAIT votes)

    Args:
        opportunity_id: Compound key ``ticker:detected_at``.
        verdicts: List of AgentVerdict objects, one per configured persona.
        opportunity: Raw opportunity dict for regime detection.
        asymmetric_result: Output from evaluate_asymmetric().

    Returns:
        CommitteeReport with all fields populated.
    """
    regime = detect_regime(opportunity)
    weights_map = REGIME_WEIGHTS.get(regime, REGIME_WEIGHTS["default"])

    # Weighted conviction
    total_weight = 0.0
    weighted_sum = 0.0
    for v in verdicts:
        w = weights_map.get(v.persona.lower(), 1.0)
        weighted_sum += v.confidence * w
        total_weight += w

    weighted_conviction = weighted_sum / total_weight if total_weight > 0 else 0.0

    # Vote tallies
    vote_counts: dict[str, int] = {"BUY": 0, "HOLD": 0, "PASS": 0, "WAIT": 0}
    for v in verdicts:
        vote_counts[v.verdict] = vote_counts.get(v.verdict, 0) + 1

    # WAIT takes precedence: if 2+ agents say WAIT, consensus is WAIT
    # This implements the "macro uncertainty" rule for Soros/Druckenmiller
    if vote_counts.get("WAIT", 0) >= 2:
        consensus = "WAIT"
        plurality = "WAIT"
    else:
        # Standard plurality voting (4 of 7 needed for clear consensus)
        plurality = max(vote_counts, key=lambda k: vote_counts[k])
        plurality_count = vote_counts[plurality]

        if plurality_count >= 4:
            consensus = plurality  # type: ignore[assignment]
        else:
            consensus = "SPLIT"

    # Dissent: agents whose verdict differs from the plurality/consensus
    if consensus != "SPLIT":
        dissent_agents = [v.persona for v in verdicts if v.verdict != consensus]
    else:
        # In a split, dissent is agents not on the top-two sides
        sorted_sides = sorted(vote_counts, key=lambda k: vote_counts[k], reverse=True)
        top_two = set(sorted_sides[:2])
        dissent_agents = [v.persona for v in verdicts if v.verdict not in top_two]

    variance_score = compute_variance_score(verdicts)

    report = CommitteeReport(
        opportunity_id=opportunity_id,
        verdicts=verdicts,
        consensus=consensus,  # type: ignore[arg-type]
        dissent_agents=dissent_agents,
        variance_score=round(variance_score, 4),
        weighted_conviction=round(weighted_conviction, 4),
        asymmetric_flag=asymmetric_result.get("is_asymmetric", False),
        asymmetric_justification=asymmetric_result.get("catalyst_justification"),
    )

    logger.info(
        "Committee report for %s — consensus=%s conviction=%.1f variance=%.2f "
        "asymmetric=%s dissent=%s regime=%s wait_votes=%d",
        opportunity_id,
        consensus,
        weighted_conviction,
        variance_score,
        report.asymmetric_flag,
        dissent_agents,
        regime,
        vote_counts.get("WAIT", 0),
    )
    return report

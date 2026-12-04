"""Committee aggregation with context-weighted voting and regime detection.

The committee aggregates the persona verdicts received into a single CommitteeReport by:
1. Detecting the market regime (macro / fundamental / momentum / chaos / default).
2. Applying regime-specific influence weights to each persona's vote.
3. Computing a direction-aware weighted conviction (see net_bullish_conviction).
4. Determining consensus and dissent (see majority_consensus and dissenters).

Every rule works on the verdicts received, so a partial committee (for example 3 of 4) is
handled the same way as a full one.

Regime weights implement the following principles:
- Macro regime (e.g. crisis, rate shocks): Soros (1.4) > Cohen (1.0) > Ackman (0.9) > Buffett (0.7)
- Fundamental regime (earnings, value plays): Buffett (1.5) > Ackman (1.2) > Cohen (0.8) > Soros (0.7)
- Momentum regime (trend, breakout): Cohen (1.5) > Soros (1.0) = Ackman (1.0) > Buffett (0.7)
- Chaos regime (geopolitical, war, crisis): Soros (1.6) > Cohen (0.9) > Ackman (0.8) > Buffett (0.6)
- Default (mixed signals): all weights equal at 1.0
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import TYPE_CHECKING

from app.agents.schemas import AgentVerdict, CommitteeReport
from app.analysis.variance import compute_variance_score

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Regime-based influence weights
# ---------------------------------------------------------------------------

# One entry per persona in app.core.config.PERSONAS (checked by tests).
REGIME_WEIGHTS: dict[str, dict[str, float]] = {
    "macro": {
        "buffett": 0.7,
        "ackman": 0.9,
        "cohen": 1.0,
        "soros": 1.4,
    },
    "fundamental": {
        "buffett": 1.5,
        "ackman": 1.2,
        "cohen": 0.8,
        "soros": 0.7,
    },
    "momentum": {
        "buffett": 0.7,
        "ackman": 1.0,
        "cohen": 1.5,
        "soros": 1.0,
    },
    "chaos": {
        "buffett": 0.6,
        "ackman": 0.8,
        "cohen": 0.9,
        "soros": 1.6,
    },
    "default": {
        "buffett": 1.0,
        "ackman": 1.0,
        "cohen": 1.0,
        "soros": 1.0,
    },
}


# ---------------------------------------------------------------------------
# Regime detection
# ---------------------------------------------------------------------------

CHAOS_KEYWORDS: frozenset[str] = frozenset({
    "geopolitical", "crisis", "war", "sanctions", "contagion",
    "black_swan", "panic", "crash", "collapse", "tariff", "trade_war",
})


def _whole_word_pattern(keyword: str) -> re.Pattern[str]:
    """A whole-word pattern; an underscore in the keyword matches a space, underscore or hyphen,
    so "trade_war" matches "trade war" and "trade-war". "war" does not match "software"."""
    words = (re.escape(word) for word in keyword.split("_"))
    return re.compile(r"\b" + r"[\s_-]".join(words) + r"\b")


_CHAOS_HEADLINE_PATTERNS: dict[str, re.Pattern[str]] = {kw: _whole_word_pattern(kw) for kw in CHAOS_KEYWORDS}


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

    # Check for chaos in both signals and news. Headline keywords match whole words only, and
    # each keyword counts once across all headlines.
    chaos_count = sum(1 for s in signal_types if s in CHAOS_KEYWORDS)
    chaos_count += sum(1 for pattern in _CHAOS_HEADLINE_PATTERNS.values() if pattern.search(news_headlines))
    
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

# Fixed order of the verdicts, used only as the last tie-break.
VERDICT_ORDER: tuple[str, ...] = ("BUY", "HOLD", "PASS", "WAIT")
# How each verdict moves conviction: BUY towards investing, PASS away from it; HOLD and WAIT are
# neutral (they add weight but no conviction).
_DIRECTION: dict[str, int] = {"BUY": 1, "HOLD": 0, "PASS": -1, "WAIT": 0}


def net_bullish_conviction(verdicts: list[AgentVerdict], weights: dict[str, float]) -> float:
    """Direction-aware conviction, 0 to 100: how strongly the committee, weighted, leans to BUY.

    Each verdict contributes confidence x weight x direction (BUY +1, PASS -1, HOLD and WAIT 0),
    divided by the total weight of all verdicts received. A net lean towards PASS is floored at 0,
    so a committee that agrees on PASS has conviction 0. A unanimous BUY committee keeps the plain
    weighted mean of its confidences.
    """
    total_weight = 0.0
    signed_sum = 0.0
    for v in verdicts:
        w = weights.get(v.persona.lower(), 1.0)
        signed_sum += v.confidence * w * _DIRECTION.get(v.verdict, 0)
        total_weight += w
    if total_weight <= 0:
        return 0.0
    return max(0.0, signed_sum / total_weight)


def majority_consensus(verdicts: list[AgentVerdict]) -> str:
    """The verdict held by a strict majority (more than half) of the verdicts received, else SPLIT.

    With 4 verdicts a majority is 3; with 3 (a partial committee) it is 2. A 2-2 tie, a 2-1-1
    spread, or any committee where no verdict has more than half is SPLIT. WAIT is treated like
    any other verdict: it needs a majority too. No verdicts at all is SPLIT.
    """
    counts = Counter(v.verdict for v in verdicts)
    for verdict in VERDICT_ORDER:
        if counts[verdict] * 2 > len(verdicts):
            return verdict
    return "SPLIT"


def ranked_sides(verdicts: list[AgentVerdict]) -> list[str]:
    """The verdicts that were cast, strongest side first.

    Sides are ordered by number of votes, then by the sum of their confidences, then by the fixed
    order BUY, HOLD, PASS, WAIT. This is the documented tie-break for "largest" and "second largest".
    """
    counts: Counter[str] = Counter()
    confidence: Counter[str] = Counter()
    for v in verdicts:
        counts[v.verdict] += 1
        confidence[v.verdict] += v.confidence
    return sorted(counts, key=lambda side: (-counts[side], -confidence[side], VERDICT_ORDER.index(side)))


def dissenters(verdicts: list[AgentVerdict], consensus: str) -> list[str]:
    """Personas that dissent, in input order.

    With a consensus: everyone whose verdict differs from it. In a SPLIT: everyone outside the two
    strongest sides (ranked_sides), so a 2-2 split has no dissent and in a 2-1-1 split the single
    vote with the lower confidence is the dissent.
    """
    if consensus != "SPLIT":
        return [v.persona for v in verdicts if v.verdict != consensus]
    top_two = set(ranked_sides(verdicts)[:2])
    return [v.persona for v in verdicts if v.verdict not in top_two]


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
    3. Weighted conviction: net_bullish_conviction (direction-aware, 0 to 100).
    4. Consensus: majority_consensus (a strict majority of the verdicts received, else SPLIT).
    5. Dissent: dissenters (documented tie-break in ranked_sides).
    6. Compute variance score.
    7. Attach asymmetric scoring result.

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

    weighted_conviction = net_bullish_conviction(verdicts, weights_map)
    consensus = majority_consensus(verdicts)
    dissent_agents = dissenters(verdicts, consensus)
    wait_votes = sum(1 for v in verdicts if v.verdict == "WAIT")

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
        wait_votes,
    )
    return report

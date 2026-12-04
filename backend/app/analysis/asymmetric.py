"""10X asymmetric bet detection layer.

Evaluates whether the committee's collective verdict signals a genuine asymmetric
opportunity — one where the potential upside (5x-10x) dramatically outweighs the
downside. This is distinct from a plain BUY signal: an asymmetric opportunity
requires a strong BUY majority (ASYMMETRIC_MIN_BUY_SHARE of the verdicts received, default
0.75: 3 of 4, or 3 of 3 in a partial committee) and high average BUY confidence
(ASYMMETRIC_MIN_AVG_CONFIDENCE, default 70). Both thresholds are inclusive and come from config.

Used by run_committee in analyse_opportunity.py after all persona verdicts arrive.
"""

from __future__ import annotations

import logging
from fractions import Fraction
from typing import TYPE_CHECKING

from app.core.config import get_settings

if TYPE_CHECKING:
    from app.agents.schemas import AgentVerdict

logger = logging.getLogger(__name__)


def evaluate_asymmetric(verdicts: list[AgentVerdict], opportunity: dict) -> dict:
    """Evaluate whether the opportunity qualifies as a 10X asymmetric bet.

    An opportunity is asymmetric when:
    - BUY verdicts are at least ASYMMETRIC_MIN_BUY_SHARE of the verdicts received (exact
      fraction comparison, so 3 of 4 meets 0.75 and 2 of 3 does not).
    - The average confidence among BUY verdicts is at least ASYMMETRIC_MIN_AVG_CONFIDENCE.

    When asymmetric, the function extracts:
    - catalyst_justification: joined upside scenarios from BUY verdicts.
    - probability_score: normalised average BUY confidence (0.0–1.0).
    - payoff_multiple: "5x-10x" if avg_confidence >= ASYMMETRIC_HIGH_PAYOFF_CONFIDENCE, else "3x-5x".
    - required_conditions: list of upside scenarios from BUY verdicts.
    - risk_flags: deduplicated risks across all verdicts.

    Args:
        verdicts: List of AgentVerdict objects from the configured personas.
        opportunity: Raw opportunity dict (used for logging context only).

    Returns:
        Dict with keys: is_asymmetric, catalyst_justification,
        probability_score, payoff_multiple, required_conditions, risk_flags.
    """
    ticker = opportunity.get("ticker", "UNKNOWN")
    settings = get_settings()

    buy_verdicts = [v for v in verdicts if v.verdict == "BUY"]
    buy_count = len(buy_verdicts)
    buy_confidence = sum(v.confidence for v in buy_verdicts)
    avg_confidence = buy_confidence / buy_count if buy_count else 0.0

    enough_buys = bool(verdicts) and (
        Fraction(buy_count, len(verdicts)) >= Fraction(repr(settings.asymmetric_min_buy_share))
    )
    # Compared on the sum so the edge is exact: 3 BUYs at 70, 70, 70 meet 70.
    confident = buy_count > 0 and buy_confidence >= settings.asymmetric_min_avg_confidence * buy_count
    is_asymmetric = enough_buys and confident

    if is_asymmetric:
        catalyst_justification = " | ".join(
            v.upside_scenario for v in buy_verdicts if v.upside_scenario
        )
        probability_score = avg_confidence / 100.0
        high_payoff = buy_confidence >= settings.asymmetric_high_payoff_confidence * buy_count
        payoff_multiple = "5x-10x" if high_payoff else "3x-5x"
        required_conditions = [v.upside_scenario for v in buy_verdicts if v.upside_scenario]

        # Deduplicate risk flags across all verdicts (order-preserving)
        seen: set[str] = set()
        risk_flags: list[str] = []
        for v in verdicts:
            for risk in v.risks:
                if risk not in seen:
                    seen.add(risk)
                    risk_flags.append(risk)

        result = {
            "is_asymmetric": True,
            "catalyst_justification": catalyst_justification,
            "probability_score": probability_score,
            "payoff_multiple": payoff_multiple,
            "required_conditions": required_conditions,
            "risk_flags": risk_flags,
        }
        logger.info(
            "Asymmetric opportunity detected for %s — buy_count=%d avg_conf=%.1f payoff=%s",
            ticker,
            buy_count,
            avg_confidence,
            payoff_multiple,
        )
    else:
        result = {
            "is_asymmetric": False,
            "catalyst_justification": None,
            "probability_score": 0.0,
            "payoff_multiple": "1x",
            "required_conditions": [],
            "risk_flags": [],
        }
        logger.info(
            "No asymmetric opportunity for %s — buy_count=%d avg_conf=%.1f",
            ticker,
            buy_count,
            avg_confidence,
        )

    return result

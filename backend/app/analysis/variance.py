"""Inter-agent variance scoring for committee validity checks.

Variance scoring prevents sycophantic consensus by rejecting committee rounds
where all personas converged to nearly identical confidence scores. A low
standard deviation indicates agents are not genuinely independent.

MINIMUM_VARIANCE_THRESHOLD defaults to 8.0 confidence points (std dev). This
means the committee is only valid when agents disagree meaningfully on how
confident they are — even if they agree on the direction (BUY/HOLD/PASS/WAIT).

Threshold is configurable via the AGENT_VARIANCE_THRESHOLD environment variable.
"""

from __future__ import annotations

import logging
import statistics
from typing import TYPE_CHECKING

from app.core.config import get_settings

if TYPE_CHECKING:
    from app.agents.schemas import AgentVerdict

logger = logging.getLogger(__name__)

MINIMUM_VARIANCE_THRESHOLD = get_settings().agent_variance_threshold


def compute_variance_score(verdicts: list[AgentVerdict]) -> float:
    """Compute standard deviation of confidence scores across agent verdicts.

    Args:
        verdicts: List of AgentVerdict objects from the configured personas (or fewer).

    Returns:
        Standard deviation of confidence scores (float).
        Returns 0.0 if fewer than two verdicts are provided.
    """
    scores = [v.confidence for v in verdicts]
    if len(scores) < 2:
        return 0.0
    return statistics.stdev(scores)


def is_committee_valid(verdicts: list[AgentVerdict]) -> bool:
    """Validate committee by checking variance is above minimum threshold.

    Args:
        verdicts: List of AgentVerdict objects from the configured personas.

    Returns:
        True if variance >= MINIMUM_VARIANCE_THRESHOLD, False otherwise.
        A False result indicates agents converged sycophantically.
        With fewer than two verdicts there is no spread to judge, so the check is skipped and
        the committee is not flagged (True).
    """
    if len(verdicts) < 2:
        logger.info("Inter-agent variance check skipped: %d verdict(s), need at least 2", len(verdicts))
        return True
    variance = compute_variance_score(verdicts)
    logger.info(
        "Inter-agent variance score: %.2f (threshold: %.2f)",
        variance,
        MINIMUM_VARIANCE_THRESHOLD,
    )
    return variance >= MINIMUM_VARIANCE_THRESHOLD

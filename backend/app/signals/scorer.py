"""Composite signal scorer (SGNL-06).

Produces a weighted 0.0-1.0 composite score from all fired signals for a ticker.
Weights are env-var configurable; unrecognised signal types are logged and get weight 0.
"""
from __future__ import annotations

import logging

from app.core.config import get_settings

logger = logging.getLogger(__name__)

WEIGHTS: dict[str, float] = get_settings().signal_weights


def compute_composite_score(signals: list[dict]) -> float:
    """Return a weighted composite score in [0.0, 1.0] for the given fired signals.

    Only signals whose signal_type is in WEIGHTS contribute to the score. Any other
    signal is logged as a warning and given weight 0; its score is not read.
    An empty signals list (or all unknown types) returns 0.0.
    """
    if not signals:
        return 0.0

    known: list[dict] = []
    for s in signals:
        if s.get("signal_type") in WEIGHTS:
            known.append(s)
        else:
            logger.warning("Unknown signal type %r: weight 0", s.get("signal_type"))

    total_weight = sum(WEIGHTS[s["signal_type"]] for s in known)

    if total_weight == 0:
        return 0.0

    weighted_sum = sum(s["score"] * WEIGHTS[s["signal_type"]] for s in known)

    return weighted_sum / total_weight

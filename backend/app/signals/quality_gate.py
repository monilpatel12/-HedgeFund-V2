"""Signal quality gate (SGNL-07).

Rejects composite scores below the configurable threshold. Primary cost control
preventing unnecessary LLM calls in Phase 3.
"""
from __future__ import annotations

from app.core.config import get_settings

QUALITY_GATE_THRESHOLD = get_settings().signal_quality_gate


def passes_gate(composite_score: float) -> bool:
    """Return True if composite_score meets or exceeds the quality gate threshold."""
    return composite_score >= QUALITY_GATE_THRESHOLD

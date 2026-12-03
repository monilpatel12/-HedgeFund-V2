import math
from collections.abc import Callable
from types import ModuleType

import pytest

from app.core.config import get_settings
from app.signals import quality_gate, scorer
from tests.factories import make_signal


def test_threshold_matches_settings() -> None:
    assert get_settings().signal_quality_gate == quality_gate.QUALITY_GATE_THRESHOLD


def test_default_threshold() -> None:
    assert quality_gate.QUALITY_GATE_THRESHOLD == 0.35


def test_threshold_is_read_from_env_at_import(reload_with_env: Callable[..., ModuleType]) -> None:
    reloaded = reload_with_env(quality_gate, SIGNAL_QUALITY_GATE="0.5")

    assert reloaded.QUALITY_GATE_THRESHOLD == 0.5
    assert reloaded.passes_gate(0.49) is False
    assert reloaded.passes_gate(0.5) is True


def test_score_exactly_at_threshold_passes() -> None:
    assert quality_gate.passes_gate(quality_gate.QUALITY_GATE_THRESHOLD) is True


def test_score_just_below_threshold_is_blocked() -> None:
    just_below = math.nextafter(quality_gate.QUALITY_GATE_THRESHOLD, 0.0)

    assert quality_gate.passes_gate(just_below) is False


@pytest.mark.parametrize(("score", "expected"), [(0.0, False), (0.2, False), (0.5, True), (1.0, True)])
def test_normal_scores(score: float, expected: bool) -> None:
    assert quality_gate.passes_gate(score) is expected


def test_none_raises() -> None:
    with pytest.raises(TypeError):
        quality_gate.passes_gate(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("score", "expected"),
    [(0.35, True), (0.34, False), (0.36, True)],
)
def test_scorer_output_around_the_gate(score: float, expected: bool) -> None:
    composite = scorer.compute_composite_score([make_signal("volume_spike", score)])

    assert quality_gate.passes_gate(composite) is expected

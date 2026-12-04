import logging
from collections.abc import Callable
from types import ModuleType

import pytest

from app.core.config import get_settings
from app.signals import scorer
from tests.factories import make_signal

DEFAULT_WEIGHTS = {
    "volume_spike": 0.25,
    "price_breakout": 0.25,
    "insider_cluster": 0.20,
    "news_catalyst": 0.20,
    "sector_momentum": 0.10,
}


# --- Weights come from settings ---


def test_weights_match_settings() -> None:
    assert get_settings().signal_weights == scorer.WEIGHTS


def test_default_weights() -> None:
    assert scorer.WEIGHTS == DEFAULT_WEIGHTS


def test_weights_are_read_from_env_at_import(reload_with_env: Callable[..., ModuleType]) -> None:
    reloaded = reload_with_env(scorer, WEIGHT_VOLUME_SPIKE="0.9", WEIGHT_SECTOR_MOMENTUM="0")

    assert reloaded.WEIGHTS["volume_spike"] == 0.9
    assert reloaded.WEIGHTS["sector_momentum"] == 0.0


# --- Hand-calculated composites (default weights) ---


def test_two_signals_match_hand_calculation() -> None:
    signals = [make_signal("volume_spike", 0.8), make_signal("insider_cluster", 0.5)]

    # (0.8 * 0.25 + 0.5 * 0.20) / (0.25 + 0.20) = 0.30 / 0.45
    assert scorer.compute_composite_score(signals) == pytest.approx(0.30 / 0.45)


def test_all_five_signals_match_hand_calculation() -> None:
    signals = [
        make_signal("volume_spike", 1.0),
        make_signal("price_breakout", 0.5),
        make_signal("insider_cluster", 0.4),
        make_signal("news_catalyst", 0.2),
        make_signal("sector_momentum", 0.0),
    ]

    # weights sum to 1.0: 0.25 + 0.125 + 0.08 + 0.04 + 0.0
    assert scorer.compute_composite_score(signals) == pytest.approx(0.495)


def test_patched_weights_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scorer, "WEIGHTS", {"volume_spike": 3.0, "news_catalyst": 1.0})
    signals = [make_signal("volume_spike", 1.0), make_signal("news_catalyst", 0.0)]

    assert scorer.compute_composite_score(signals) == pytest.approx(0.75)


# --- Empty and None input ---


def test_empty_list_scores_zero() -> None:
    assert scorer.compute_composite_score([]) == 0.0


def test_none_scores_zero() -> None:
    assert scorer.compute_composite_score(None) == 0.0  # type: ignore[arg-type]


def test_only_unknown_signal_types_score_zero() -> None:
    assert scorer.compute_composite_score([make_signal("unknown_type", 1.0)]) == 0.0


def test_unknown_signal_type_is_ignored_in_a_mix() -> None:
    signals = [make_signal("volume_spike", 0.6), make_signal("unknown_type", 1.0)]

    assert scorer.compute_composite_score(signals) == pytest.approx(0.6)


def test_all_known_types_with_zero_weight_score_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scorer, "WEIGHTS", {"volume_spike": 0.0})

    assert scorer.compute_composite_score([make_signal("volume_spike", 1.0)]) == 0.0


def test_unknown_signal_type_without_score_is_ignored_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    signals = [make_signal("volume_spike", 0.5), {"signal_type": "unknown_type"}, {"score": 1.0}]

    with caplog.at_level(logging.WARNING, logger=scorer.__name__):
        assert scorer.compute_composite_score(signals) == pytest.approx(0.5)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["Unknown signal type 'unknown_type': weight 0", "Unknown signal type None: weight 0"]


# --- Boundaries ---


@pytest.mark.parametrize("score", [0.0, 1.0])
def test_score_range_endpoints_pass_through(score: float) -> None:
    assert scorer.compute_composite_score([make_signal("volume_spike", score)]) == score


def test_single_signal_returns_its_own_score_regardless_of_weight() -> None:
    # NOTE: the composite is a weighted mean over the signals that fired, not a weighted sum
    # over all five types. One low-weight signal scores the same as one high-weight signal.
    low_weight = scorer.compute_composite_score([make_signal("sector_momentum", 0.5)])
    high_weight = scorer.compute_composite_score([make_signal("volume_spike", 0.5)])

    assert low_weight == pytest.approx(0.5)
    assert high_weight == pytest.approx(0.5)


def test_extra_weaker_signal_lowers_the_composite() -> None:
    # NOTE: more corroborating evidence can lower the score (weighted mean), which can push an
    # opportunity below the quality gate.
    alone = scorer.compute_composite_score([make_signal("volume_spike", 0.9)])
    with_weak = scorer.compute_composite_score([make_signal("volume_spike", 0.9), make_signal("news_catalyst", 0.1)])

    assert with_weak < alone


# --- Ties and duplicates ---


def test_equal_scores_give_that_score() -> None:
    signals = [
        make_signal("volume_spike", 0.4),
        make_signal("insider_cluster", 0.4),
        make_signal("sector_momentum", 0.4),
    ]

    assert scorer.compute_composite_score(signals) == pytest.approx(0.4)


def test_duplicate_signal_types_are_each_counted() -> None:
    signals = [
        make_signal("volume_spike", 0.2),
        make_signal("volume_spike", 0.8),
        make_signal("insider_cluster", 0.5),
    ]

    # (0.2 * 0.25 + 0.8 * 0.25 + 0.5 * 0.20) / (0.25 + 0.25 + 0.20) = 0.35 / 0.70
    assert scorer.compute_composite_score(signals) == pytest.approx(0.5)

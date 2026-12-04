from collections.abc import Callable
from types import ModuleType

import pytest

from app.analysis import variance
from app.core.config import get_settings
from tests.factories import make_verdicts


def confidences(*values: int) -> list:
    return make_verdicts(*(("BUY", v) for v in values))


@pytest.fixture
def threshold_8(monkeypatch: pytest.MonkeyPatch) -> float:
    monkeypatch.setattr(variance, "MINIMUM_VARIANCE_THRESHOLD", 8.0)
    return 8.0


# --- Threshold comes from settings ---


def test_threshold_matches_settings() -> None:
    assert get_settings().agent_variance_threshold == variance.MINIMUM_VARIANCE_THRESHOLD


def test_default_threshold() -> None:
    assert variance.MINIMUM_VARIANCE_THRESHOLD == 8.0


def test_threshold_is_read_from_env_at_import(reload_with_env: Callable[..., ModuleType]) -> None:
    reloaded = reload_with_env(variance, AGENT_VARIANCE_THRESHOLD="12.5")

    assert reloaded.MINIMUM_VARIANCE_THRESHOLD == 12.5


# --- compute_variance_score ---


def test_variance_is_the_sample_standard_deviation() -> None:
    # Sample (n - 1) standard deviation, not population: population would give 50.0.
    assert variance.compute_variance_score(confidences(0, 100)) == pytest.approx(70.7107, abs=1e-4)


def test_symmetric_spread_gives_exact_value() -> None:
    assert variance.compute_variance_score(confidences(42, 50, 58)) == 8.0


def test_identical_confidences_give_zero() -> None:
    assert variance.compute_variance_score(confidences(70, 70, 70, 70)) == 0.0


def test_verdict_direction_is_ignored() -> None:
    mixed = make_verdicts(("BUY", 42), ("PASS", 50), ("WAIT", 58))

    assert variance.compute_variance_score(mixed) == 8.0


@pytest.mark.parametrize("values", [(), (73,)], ids=["empty", "single"])
def test_fewer_than_two_verdicts_give_zero(values: tuple[int, ...]) -> None:
    assert variance.compute_variance_score(confidences(*values)) == 0.0


def test_none_raises() -> None:
    with pytest.raises(TypeError):
        variance.compute_variance_score(None)  # type: ignore[arg-type]


# --- is_committee_valid ---


def test_variance_exactly_at_threshold_is_valid(threshold_8: float) -> None:
    assert variance.is_committee_valid(confidences(42, 50, 58)) is True


def test_variance_below_threshold_is_flagged(threshold_8: float) -> None:
    assert variance.is_committee_valid(confidences(43, 50, 57)) is False


def test_variance_above_threshold_is_valid(threshold_8: float) -> None:
    assert variance.is_committee_valid(confidences(20, 50, 80)) is True


def test_identical_confidences_are_flagged(threshold_8: float) -> None:
    assert variance.is_committee_valid(confidences(65, 65, 65, 65, 65, 65, 65)) is False


@pytest.mark.parametrize("values", [(), (90,)], ids=["empty", "single"])
def test_fewer_than_two_verdicts_are_not_flagged(threshold_8: float, values: tuple[int, ...]) -> None:
    # With 0 or 1 verdicts there is no spread to judge, so the check is skipped.
    assert variance.is_committee_valid(confidences(*values)) is True


def test_two_identical_verdicts_are_judged(threshold_8: float) -> None:
    # Two verdicts are the smallest committee the check runs on.
    assert variance.is_committee_valid(confidences(70, 70)) is False


@pytest.mark.parametrize(
    ("values", "valid"),
    [((70, 70, 70, 70), False), ((50, 60, 70, 80), True), ((70, 70, 70), False), ((50, 65, 80), True)],
    ids=["unanimous_4", "spread_4", "unanimous_partial_3", "spread_partial_3"],
)
def test_four_and_three_verdict_committees(threshold_8: float, values: tuple[int, ...], valid: bool) -> None:
    assert variance.is_committee_valid(confidences(*values)) is valid

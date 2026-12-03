"""Committee tests that do not depend on which personas exist.

Persona names and weights are read from REGIME_WEIGHTS, and no test here relies on the
"4 votes for consensus" threshold. Those live in test_committee_persona_set.py.
"""

from typing import Any

import pytest

from app.analysis.committee import REGIME_WEIGHTS, aggregate_committee, detect_regime
from app.analysis.variance import compute_variance_score
from tests.factories import OPPORTUNITY_ID, make_asymmetric_result, make_verdict, make_verdicts

# One signal type that triggers each non-default regime.
REGIME_TRIGGERS = {
    "chaos": "geopolitical",
    "macro": "yield_curve",
    "fundamental": "earnings_quality",
    "momentum": "momentum_breakout",
}


def opportunity_with(*signal_types: str, headlines: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "ticker": "TEST",
        "signals": [{"signal_type": st, "score": 0.5} for st in signal_types],
        "news": [{"headline": h} for h in headlines],
    }


def aggregate(verdicts: list, opportunity: dict[str, Any] | None = None, asymmetric: dict[str, Any] | None = None):
    return aggregate_committee(
        OPPORTUNITY_ID,
        verdicts,
        opportunity if opportunity is not None else {},
        asymmetric if asymmetric is not None else make_asymmetric_result(),
    )


# --- detect_regime: normal cases ---


@pytest.mark.parametrize(
    ("signal_type", "regime"),
    [
        ("volume_spike", "momentum"),
        ("price_breakout", "momentum"),
        ("sector_momentum", "macro"),
        ("insider_cluster", "fundamental"),
        ("news_catalyst", "fundamental"),
    ],
)
def test_regime_for_each_detector_signal_type(signal_type: str, regime: str) -> None:
    assert detect_regime(opportunity_with(signal_type)) == regime


@pytest.mark.parametrize(("regime", "signal_type"), REGIME_TRIGGERS.items())
def test_regime_trigger_signal_types(regime: str, signal_type: str) -> None:
    assert detect_regime(opportunity_with(signal_type)) == regime


def test_dominant_regime_wins() -> None:
    assert detect_regime(opportunity_with("volume_spike", "price_breakout", "insider_cluster")) == "momentum"


def test_scan_market_opportunity_shape() -> None:
    opportunity = {
        "ticker": "TEST",
        "composite_score": 0.6,
        "signals": [{"signal_type": "insider_cluster", "score": 0.7}, {"signal_type": "news_catalyst", "score": 0.4}],
        "detected_at": "2026-01-02T15:30:00+00:00",
    }

    assert detect_regime(opportunity) == "fundamental"


def test_signals_may_be_plain_strings_in_any_case() -> None:
    assert detect_regime({"signals": ["VOLUME_SPIKE", "Price_Breakout"]}) == "momentum"


def test_top_level_signal_type_is_counted() -> None:
    assert detect_regime({"signal_type": "Insider_Cluster"}) == "fundamental"


def test_chaos_keyword_in_headline() -> None:
    assert detect_regime(opportunity_with(headlines=("New sanctions announced",))) == "chaos"


def test_headline_keywords_match_inside_other_words() -> None:
    # NOTE: headline keywords are substring matches, so "war" inside "software" or "award" counts
    # as a chaos signal (app/analysis/committee.py:156).
    assert detect_regime(opportunity_with(headlines=("Company wins software award",))) == "chaos"


def test_each_chaos_keyword_counts_once_across_all_headlines() -> None:
    opportunity = opportunity_with(
        "volume_spike", "price_breakout", headlines=("Debt crisis deepens", "Crisis spreads", "Crisis talks")
    )

    assert detect_regime(opportunity) == "momentum"


# --- detect_regime: empty and None ---


@pytest.mark.parametrize(
    "opportunity",
    [
        {},
        {"signals": []},
        {"signals": None},
        {"signals": "volume_spike"},
        {"signals": [{"signal_type": ""}, {"score": 0.5}, 42]},
        {"signals": [{"signal_type": "unknown_type"}]},
        {"news": [{"headline": "Quiet day"}, "not a dict"]},
    ],
)
def test_no_recognised_signals_gives_default(opportunity: dict[str, Any]) -> None:
    assert detect_regime(opportunity) == "default"


def test_none_opportunity_raises() -> None:
    with pytest.raises(AttributeError):
        detect_regime(None)  # type: ignore[arg-type]


# --- detect_regime: ties go to the earlier regime (chaos, macro, fundamental, momentum) ---


@pytest.mark.parametrize(
    ("signal_types", "regime"),
    [
        (("geopolitical", "yield_curve"), "chaos"),
        (("yield_curve", "insider_cluster"), "macro"),
        (("insider_cluster", "volume_spike"), "fundamental"),
        (("sector_momentum", "volume_spike"), "macro"),
        (("geopolitical", "volume_spike"), "chaos"),
    ],
)
def test_regime_ties(signal_types: tuple[str, ...], regime: str) -> None:
    assert detect_regime(opportunity_with(*signal_types)) == regime


# --- Regime weighting ---


@pytest.mark.parametrize(("regime", "signal_type"), REGIME_TRIGGERS.items())
def test_regime_weights_are_applied(regime: str, signal_type: str) -> None:
    weights = REGIME_WEIGHTS[regime]
    heaviest = max(weights, key=lambda p: weights[p])
    lightest = min(weights, key=lambda p: weights[p])
    verdicts = [make_verdict("BUY", 90, persona=heaviest), make_verdict("PASS", 30, persona=lightest)]

    report = aggregate(verdicts, opportunity_with(signal_type))

    expected = (90 * weights[heaviest] + 30 * weights[lightest]) / (weights[heaviest] + weights[lightest])
    assert report.weighted_conviction == pytest.approx(round(expected, 4))
    assert report.weighted_conviction > 60  # the higher-weighted persona pulls above the plain mean


def test_default_regime_is_a_plain_mean() -> None:
    report = aggregate(make_verdicts(("BUY", 90), ("PASS", 30), ("HOLD", 60)))

    assert report.weighted_conviction == pytest.approx(60.0)


def test_unknown_persona_gets_weight_one() -> None:
    weights = REGIME_WEIGHTS["fundamental"]
    known = max(weights, key=lambda p: weights[p])
    verdicts = [make_verdict("BUY", 90, persona="not_a_persona"), make_verdict("BUY", 30, persona=known)]

    report = aggregate(verdicts, opportunity_with(REGIME_TRIGGERS["fundamental"]))

    expected = (90 * 1.0 + 30 * weights[known]) / (1.0 + weights[known])
    assert report.weighted_conviction == pytest.approx(round(expected, 4))


def test_persona_lookup_is_case_insensitive() -> None:
    weights = REGIME_WEIGHTS["fundamental"]
    heaviest = max(weights, key=lambda p: weights[p])
    lightest = min(weights, key=lambda p: weights[p])
    opportunity = opportunity_with(REGIME_TRIGGERS["fundamental"])

    lower = aggregate(
        [make_verdict("BUY", 90, persona=heaviest), make_verdict("BUY", 30, persona=lightest)],
        opportunity,
    )
    upper = aggregate(
        [make_verdict("BUY", 90, persona=heaviest.upper()), make_verdict("BUY", 30, persona=lightest.upper())],
        opportunity,
    )

    assert upper.weighted_conviction == lower.weighted_conviction


def test_weighted_conviction_is_rounded_to_four_places() -> None:
    report = aggregate(make_verdicts(("BUY", 1), ("BUY", 2), ("BUY", 2)))

    assert report.weighted_conviction == 1.6667


# --- WAIT rule ---


@pytest.mark.parametrize(
    "votes",
    [
        (("WAIT", 50), ("WAIT", 50)),
        (("WAIT", 50), ("WAIT", 50), ("BUY", 90), ("BUY", 90)),
        (("BUY", 90), ("WAIT", 10), ("BUY", 90), ("PASS", 50), ("WAIT", 10), ("BUY", 90), ("BUY", 90)),
        (("WAIT", 50), ("WAIT", 50), ("WAIT", 50)),
    ],
    ids=["two_wait_only", "tie_with_buy", "two_wait_vs_buy_majority", "all_wait"],
)
def test_two_or_more_wait_votes_give_wait(votes: tuple[tuple[str, int], ...]) -> None:
    assert aggregate(make_verdicts(*votes)).consensus == "WAIT"


@pytest.mark.parametrize(
    "votes",
    [(("WAIT", 50),), (("WAIT", 50), ("BUY", 50)), (("WAIT", 50), ("PASS", 50), ("PASS", 50))],
)
def test_one_wait_vote_does_not_give_wait(votes: tuple[tuple[str, int], ...]) -> None:
    assert aggregate(make_verdicts(*votes)).consensus != "WAIT"


def test_wait_consensus_dissent_is_everyone_not_waiting_in_input_order() -> None:
    verdicts = make_verdicts(("BUY", 80), ("WAIT", 40), ("PASS", 20), ("WAIT", 40), ("HOLD", 50))

    report = aggregate(verdicts)

    assert report.dissent_agents == ["persona_1", "persona_3", "persona_5"]


def test_unanimous_wait_has_no_dissent() -> None:
    assert aggregate(make_verdicts(("WAIT", 50), ("WAIT", 60))).dissent_agents == []


# --- Empty input ---


def test_no_verdicts() -> None:
    report = aggregate([])

    assert report.weighted_conviction == 0.0
    assert report.consensus == "SPLIT"
    assert report.dissent_agents == []
    assert report.variance_score == 0.0
    assert report.verdicts == []


# --- Variance and asymmetric pass-through ---


def test_variance_score_is_the_rounded_variance() -> None:
    verdicts = make_verdicts(("BUY", 10), ("BUY", 55), ("PASS", 77))

    assert aggregate(verdicts).variance_score == round(compute_variance_score(verdicts), 4)


def test_asymmetric_result_is_copied_onto_the_report() -> None:
    asymmetric = make_asymmetric_result(is_asymmetric=True, catalyst_justification="new product | margin expansion")

    report = aggregate(make_verdicts(("BUY", 80)), asymmetric=asymmetric)

    assert report.asymmetric_flag is True
    assert report.asymmetric_justification == "new product | margin expansion"


def test_missing_asymmetric_keys_default_to_false_and_none() -> None:
    report = aggregate(make_verdicts(("BUY", 80)), asymmetric={})

    assert report.asymmetric_flag is False
    assert report.asymmetric_justification is None


def test_report_carries_id_and_verdicts() -> None:
    verdicts = make_verdicts(("BUY", 80), ("PASS", 20))

    report = aggregate(verdicts)

    assert report.opportunity_id == OPPORTUNITY_ID
    assert report.verdicts == verdicts

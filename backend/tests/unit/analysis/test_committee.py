"""Committee tests that do not depend on which personas exist.

Persona names and weights are read from REGIME_WEIGHTS; neutral names (persona_1, ...) get
weight 1.0. Tests that name the real personas live in test_committee_persona_set.py.
"""

from typing import Any

import pytest

from app.analysis.committee import (
    REGIME_WEIGHTS,
    aggregate_committee,
    detect_regime,
    majority_consensus,
    net_bullish_conviction,
    ranked_sides,
)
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


@pytest.mark.parametrize(
    "headline",
    ["Company wins software award", "Analysts issue a warning", "Crashed servers restored", "Warfarin trial"],
)
def test_headline_keywords_do_not_match_inside_other_words(headline: str) -> None:
    assert detect_regime(opportunity_with(headlines=(headline,))) == "default"


@pytest.mark.parametrize(
    "headline",
    ["War breaks out", "Fears of war.", "New sanctions, again", "Trade war fears", "Trade-war fears", "A black swan"],
)
def test_headline_keywords_match_whole_words(headline: str) -> None:
    assert detect_regime(opportunity_with(headlines=(headline,))) == "chaos"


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
    verdicts = [make_verdict("BUY", 90, persona=heaviest), make_verdict("BUY", 30, persona=lightest)]

    report = aggregate(verdicts, opportunity_with(signal_type))

    expected = (90 * weights[heaviest] + 30 * weights[lightest]) / (weights[heaviest] + weights[lightest])
    assert report.weighted_conviction == pytest.approx(round(expected, 4))
    assert report.weighted_conviction > 60  # the higher-weighted persona pulls above the plain mean


def test_default_regime_conviction_is_buy_minus_pass_over_all_verdicts() -> None:
    # (90 - 30 + 0) / 3: PASS subtracts, HOLD adds weight but no conviction.
    report = aggregate(make_verdicts(("BUY", 90), ("PASS", 30), ("HOLD", 60)))

    assert report.weighted_conviction == pytest.approx(20.0)


# --- Direction-aware conviction ---


@pytest.mark.parametrize(
    ("votes", "conviction"),
    [
        ((("BUY", 80), ("BUY", 80), ("BUY", 80), ("BUY", 80)), 80.0),  # unanimous BUY: the mean
        ((("BUY", 80), ("BUY", 60), ("BUY", 70), ("PASS", 70)), 35.0),  # 3-1: (210 - 70) / 4
        ((("BUY", 80), ("BUY", 80), ("PASS", 80), ("PASS", 80)), 0.0),  # 2-2: cancels out
        ((("BUY", 90), ("BUY", 60), ("HOLD", 50), ("HOLD", 50)), 37.5),  # HOLD dilutes: 150 / 4
        ((("BUY", 90), ("BUY", 90), ("WAIT", 90)), 60.0),  # partial 3 of 4: 180 / 3
        ((("PASS", 90), ("PASS", 90), ("PASS", 90), ("PASS", 90)), 0.0),  # unanimous PASS
        ((("PASS", 90), ("PASS", 90), ("PASS", 90), ("BUY", 95)), 0.0),  # net PASS is floored at 0
    ],
    ids=["unanimous_buy", "3-1", "2-2", "hold_dilutes", "partial_3_of_4", "unanimous_pass", "pass_majority"],
)
def test_net_bullish_conviction(votes: tuple[tuple[str, int], ...], conviction: float) -> None:
    assert net_bullish_conviction(make_verdicts(*votes), {}) == pytest.approx(conviction)


def test_conviction_of_no_verdicts_is_zero() -> None:
    assert net_bullish_conviction([], {}) == 0.0


def test_zero_weights_give_zero_conviction() -> None:
    assert net_bullish_conviction(make_verdicts(("BUY", 90)), {"persona_1": 0.0}) == 0.0


# --- Consensus: a strict majority of the verdicts received ---


@pytest.mark.parametrize(
    ("verdicts", "consensus"),
    [
        (("BUY", "BUY", "BUY", "BUY"), "BUY"),  # unanimous
        (("PASS", "PASS", "PASS", "PASS"), "PASS"),
        (("HOLD", "HOLD", "HOLD", "BUY"), "HOLD"),  # 3-1
        (("BUY", "BUY", "BUY", "PASS"), "BUY"),
        (("BUY", "BUY", "PASS", "PASS"), "SPLIT"),  # 2-2: exactly half is not a majority
        (("BUY", "BUY", "HOLD", "PASS"), "SPLIT"),  # 2-1-1
        (("BUY", "HOLD", "PASS", "WAIT"), "SPLIT"),  # 1-1-1-1
        (("BUY", "BUY", "PASS"), "BUY"),  # partial 3 of 4: 2 of 3 is a majority
        (("BUY", "HOLD", "PASS"), "SPLIT"),  # partial, no majority
        (("WAIT", "WAIT", "WAIT", "BUY"), "WAIT"),  # WAIT needs a majority like any verdict
        (("BUY",), "BUY"),
        ((), "SPLIT"),
    ],
)
def test_majority_consensus(verdicts: tuple[str, ...], consensus: str) -> None:
    assert majority_consensus(make_verdicts(*((v, 50) for v in verdicts))) == consensus


def test_majority_needs_more_than_half_of_an_odd_committee() -> None:
    votes = make_verdicts(("BUY", 50), ("BUY", 50), ("BUY", 50), ("PASS", 50), ("PASS", 50))

    assert majority_consensus(votes) == "BUY"
    assert majority_consensus(votes[1:]) == "SPLIT"  # 2 of 4


# --- Split dissent: the documented tie-break ---


def test_sides_rank_by_votes_then_confidence_then_fixed_order() -> None:
    votes = make_verdicts(("PASS", 40), ("HOLD", 70), ("BUY", 70), ("WAIT", 10), ("PASS", 40))

    # PASS has 2 votes; HOLD and BUY tie on 1 vote and 70 confidence, so BUY comes first by the
    # fixed order BUY, HOLD, PASS, WAIT; WAIT has the lowest confidence.
    assert ranked_sides(votes) == ["PASS", "BUY", "HOLD", "WAIT"]


def test_split_tie_for_second_goes_to_the_side_with_more_confidence() -> None:
    report = aggregate(make_verdicts(("BUY", 60), ("BUY", 60), ("HOLD", 40), ("PASS", 80)))

    assert report.consensus == "SPLIT"
    assert report.dissent_agents == ["persona_3"]  # HOLD (40) loses second place to PASS (80)


def test_split_tie_for_second_with_equal_confidence_goes_to_the_fixed_order() -> None:
    report = aggregate(make_verdicts(("PASS", 60), ("PASS", 60), ("WAIT", 50), ("HOLD", 50)))

    assert report.dissent_agents == ["persona_3"]  # HOLD comes before WAIT


def test_two_two_split_has_no_dissent() -> None:
    report = aggregate(make_verdicts(("BUY", 90), ("PASS", 10), ("BUY", 20), ("PASS", 80)))

    assert (report.consensus, report.dissent_agents) == ("SPLIT", [])


def test_split_ranking_does_not_depend_on_input_order() -> None:
    votes = [("BUY", 60), ("BUY", 60), ("HOLD", 40), ("PASS", 80)]

    forward = aggregate(make_verdicts(*votes)).dissent_agents
    backward = aggregate(make_verdicts(*reversed(votes))).dissent_agents

    assert (forward, backward) == (["persona_3"], ["persona_2"])  # the HOLD voter both times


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


# --- WAIT is an ordinary verdict ---


@pytest.mark.parametrize(
    ("votes", "consensus"),
    [
        ((("WAIT", 50), ("WAIT", 50)), "WAIT"),
        ((("WAIT", 50), ("WAIT", 50), ("WAIT", 50)), "WAIT"),
        ((("WAIT", 50),), "WAIT"),
        ((("WAIT", 50), ("WAIT", 50), ("BUY", 90), ("BUY", 90)), "SPLIT"),  # 2-2: no WAIT precedence
        ((("WAIT", 50), ("BUY", 50)), "SPLIT"),
        ((("WAIT", 50), ("PASS", 50), ("PASS", 50)), "PASS"),
        ((("BUY", 90), ("WAIT", 10), ("BUY", 90), ("PASS", 50), ("WAIT", 10), ("BUY", 90), ("BUY", 90)), "BUY"),
    ],
    ids=["two_wait_only", "all_wait", "single_wait", "two_wait_two_buy", "one_wait_one_buy",
         "one_wait_two_pass", "two_wait_vs_buy_majority"],
)
def test_wait_needs_a_majority(votes: tuple[tuple[str, int], ...], consensus: str) -> None:
    assert aggregate(make_verdicts(*votes)).consensus == consensus


def test_wait_consensus_dissent_is_everyone_not_waiting_in_input_order() -> None:
    verdicts = make_verdicts(("BUY", 80), ("WAIT", 40), ("WAIT", 40), ("PASS", 20), ("WAIT", 50))

    report = aggregate(verdicts)

    assert report.consensus == "WAIT"
    assert report.dissent_agents == ["persona_1", "persona_4"]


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

import pytest
from pydantic import ValidationError

from app.analysis.asymmetric import evaluate_asymmetric
from app.analysis.cio import conviction_score, make_cio_decision
from app.analysis.committee import aggregate_committee
from app.core.config import Settings
from tests.factories import OPPORTUNITY_ID, make_report, make_verdict, make_verdicts

# --- Allocation tiers: >=80 -> 8, >=65 -> 5, >=50 -> 3, >=35 -> 1.5, else 0 ---


@pytest.mark.parametrize(
    ("conviction", "allocation"),
    [
        (100.0, 8.0),
        (80.0, 8.0),
        (79.0, 5.0),
        (65.0, 5.0),
        (64.0, 3.0),
        (50.0, 3.0),
        (49.0, 1.5),
        (35.0, 1.5),
        (34.0, 0.0),
        (0.0, 0.0),
    ],
)
def test_allocation_tiers(conviction: float, allocation: float) -> None:
    decision = make_cio_decision(make_report(consensus="BUY", weighted_conviction=conviction))

    assert decision.suggested_allocation_pct == allocation


@pytest.mark.parametrize(
    ("weighted_conviction", "score", "allocation"),
    [
        (79.4999, 79, 5.0),
        (79.5, 80, 8.0),
        (64.4999, 64, 3.0),
        (64.5, 65, 5.0),
        (65.5, 66, 5.0),
        (49.4999, 49, 1.5),
        (49.5, 50, 3.0),
        (34.4999, 34, 0.0),
        (34.5, 35, 1.5),
        (35.5, 36, 1.5),
    ],
)
def test_conviction_rounds_half_up_at_tier_edges(weighted_conviction: float, score: int, allocation: float) -> None:
    # Halves always round up (no round-half-to-even), and the tiers compare the integer score.
    decision = make_cio_decision(make_report(consensus="BUY", weighted_conviction=weighted_conviction))

    assert decision.conviction_score == score
    assert decision.suggested_allocation_pct == allocation


@pytest.mark.parametrize(
    ("weighted_conviction", "score"),
    [(0.0, 0), (0.4999, 0), (0.5, 1), (2.5, 3), (99.5, 100), (100.0, 100), (-3.0, 0), (150.0, 100)],
)
def test_conviction_score(weighted_conviction: float, score: int) -> None:
    assert conviction_score(weighted_conviction) == score


# --- Asymmetric multiplier: 1.5x, capped at 10 ---


@pytest.mark.parametrize(
    ("conviction", "allocation"),
    [(80.0, 10.0), (65.0, 7.5), (50.0, 4.5), (35.0, 2.25), (34.0, 0.0)],
)
def test_asymmetric_multiplier(conviction: float, allocation: float) -> None:
    report = make_report(consensus="BUY", weighted_conviction=conviction, asymmetric_flag=True)

    assert make_cio_decision(report).suggested_allocation_pct == allocation


# --- Final verdict mapping ---


@pytest.mark.parametrize(
    ("consensus", "conviction", "verdict"),
    [
        ("WAIT", 90.0, "WAIT"),
        ("WAIT", 0.0, "WAIT"),
        ("BUY", 100.0, "INVEST"),
        ("BUY", 40.0, "INVEST"),
        ("BUY", 39.5, "INVEST"),  # rounds half up to 40
        ("BUY", 39.4999, "MONITOR"),
        ("BUY", 39.0, "MONITOR"),
        ("BUY", 0.0, "MONITOR"),
        ("SPLIT", 40.0, "MONITOR"),
        ("SPLIT", 39.5, "MONITOR"),
        ("SPLIT", 39.4999, "PASS"),
        ("SPLIT", 39.0, "PASS"),
        ("HOLD", 0.0, "MONITOR"),
        ("HOLD", 100.0, "MONITOR"),
        ("PASS", 100.0, "PASS"),  # a PASS consensus never becomes MONITOR
        ("PASS", 45.0, "PASS"),
        ("PASS", 44.0, "PASS"),
        ("PASS", 0.0, "PASS"),
    ],
)
def test_final_verdict_mapping(consensus: str, conviction: float, verdict: str) -> None:
    decision = make_cio_decision(make_report(consensus=consensus, weighted_conviction=conviction))

    assert decision.final_verdict == verdict


def test_wait_forces_zero_allocation_even_when_asymmetric() -> None:
    report = make_report(consensus="WAIT", weighted_conviction=95.0, asymmetric_flag=True)

    assert make_cio_decision(report).suggested_allocation_pct == 0.0


@pytest.mark.parametrize("persona_count", [4, 3], ids=["full", "partial_3_of_4"])
def test_confident_pass_committee_stays_pass_with_no_allocation(persona_count: int) -> None:
    # End to end: a committee 90% sure of PASS has conviction 0, so PASS and the 0% tier.
    verdicts = make_verdicts(*[("PASS", 90)] * persona_count)
    report = aggregate_committee(OPPORTUNITY_ID, verdicts, {}, evaluate_asymmetric(verdicts, {}))

    decision = make_cio_decision(report)

    assert (report.consensus, report.weighted_conviction) == ("PASS", 0.0)
    assert decision.final_verdict == "PASS"
    assert decision.suggested_allocation_pct == 0.0


def test_three_one_buy_committee_end_to_end() -> None:
    # (90 + 80 + 70 - 60) / 4 = 45 -> INVEST at the 1.5% tier; 3 of 4 BUY averaging 80 is asymmetric.
    verdicts = make_verdicts(("BUY", 90), ("BUY", 80), ("BUY", 70), ("PASS", 60))
    report = aggregate_committee(OPPORTUNITY_ID, verdicts, {}, evaluate_asymmetric(verdicts, {}))

    decision = make_cio_decision(report)

    assert (report.consensus, report.weighted_conviction, report.asymmetric_flag) == ("BUY", 45.0, True)
    assert (decision.final_verdict, decision.suggested_allocation_pct) == ("INVEST", 2.25)


def test_two_two_committee_end_to_end() -> None:
    verdicts = make_verdicts(("BUY", 90), ("BUY", 90), ("PASS", 60), ("PASS", 60))
    report = aggregate_committee(OPPORTUNITY_ID, verdicts, {}, evaluate_asymmetric(verdicts, {}))

    decision = make_cio_decision(report)

    # (180 - 120) / 4 = 15: SPLIT below 40 is PASS.
    assert (report.consensus, report.weighted_conviction) == ("SPLIT", 15.0)
    assert (decision.final_verdict, decision.suggested_allocation_pct) == ("PASS", 0.0)


def test_pass_verdict_can_carry_an_allocation() -> None:
    # NOTE: the allocation tier and the asymmetric multiplier ignore the final verdict (except WAIT),
    # so a PASS can come with a non-zero allocation.
    decision = make_cio_decision(make_report(consensus="PASS", weighted_conviction=44.0, asymmetric_flag=True))

    assert decision.final_verdict == "PASS"
    assert decision.suggested_allocation_pct == 2.25


# --- Risk rating from variance: >25 VERY_HIGH, >15 HIGH, >8 MEDIUM, else LOW ---


@pytest.mark.parametrize(
    ("variance", "rating"),
    [
        (0.0, "LOW"),
        (8.0, "LOW"),
        (8.01, "MEDIUM"),
        (15.0, "MEDIUM"),
        (15.01, "HIGH"),
        (25.0, "HIGH"),
        (25.01, "VERY_HIGH"),
    ],
)
def test_risk_rating(variance: float, rating: str) -> None:
    assert make_cio_decision(make_report(variance_score=variance)).risk_rating == rating


@pytest.mark.parametrize(
    ("variance", "rating"),
    [(5.0, "LOW"), (5.01, "MEDIUM"), (10.0, "MEDIUM"), (10.01, "HIGH"), (20.0, "HIGH"), (20.01, "VERY_HIGH")],
)
def test_risk_cutoffs_come_from_config(monkeypatch: pytest.MonkeyPatch, variance: float, rating: str) -> None:
    monkeypatch.setenv("CIO_RISK_MEDIUM_ABOVE", "5")
    monkeypatch.setenv("CIO_RISK_HIGH_ABOVE", "10")
    monkeypatch.setenv("CIO_RISK_VERY_HIGH_ABOVE", "20")

    assert make_cio_decision(make_report(variance_score=variance)).risk_rating == rating


@pytest.mark.parametrize(
    ("medium", "high", "very_high"),
    [("16", "15", "25"), ("8", "26", "25"), ("30", "15", "25")],
)
def test_risk_cutoffs_must_ascend(monkeypatch: pytest.MonkeyPatch, medium: str, high: str, very_high: str) -> None:
    monkeypatch.setenv("CIO_RISK_MEDIUM_ABOVE", medium)
    monkeypatch.setenv("CIO_RISK_HIGH_ABOVE", high)
    monkeypatch.setenv("CIO_RISK_VERY_HIGH_ABOVE", very_high)

    with pytest.raises(ValidationError, match="CIO risk cutoffs must ascend"):
        Settings()  # type: ignore[call-arg]


def test_equal_risk_cutoffs_are_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CIO_RISK_MEDIUM_ABOVE", "CIO_RISK_HIGH_ABOVE", "CIO_RISK_VERY_HIGH_ABOVE"):
        monkeypatch.setenv(name, "10")

    assert make_cio_decision(make_report(variance_score=10.01)).risk_rating == "VERY_HIGH"


# --- Time horizon: mode of verdict horizons ---


def test_time_horizon_is_the_most_common() -> None:
    verdicts = [
        make_verdict(time_horizon="1-3 months"),
        make_verdict(time_horizon="6-12 months"),
        make_verdict(time_horizon="6-12 months"),
    ]

    assert make_cio_decision(make_report(verdicts=verdicts)).time_horizon == "6-12 months"


def test_time_horizon_tie_goes_to_the_first_seen() -> None:
    verdicts = [
        make_verdict(time_horizon="1-3 months"),
        make_verdict(time_horizon="6-12 months"),
        make_verdict(time_horizon="6-12 months"),
        make_verdict(time_horizon="1-3 months"),
    ]

    assert make_cio_decision(make_report(verdicts=verdicts)).time_horizon == "1-3 months"


def test_empty_time_horizons_are_ignored() -> None:
    verdicts = [make_verdict(time_horizon=""), make_verdict(time_horizon=""), make_verdict(time_horizon="1 year")]

    assert make_cio_decision(make_report(verdicts=verdicts)).time_horizon == "1 year"


def test_no_horizons_gives_unknown() -> None:
    verdicts = [make_verdict(time_horizon="")]

    assert make_cio_decision(make_report(verdicts=verdicts)).time_horizon == "unknown"


# --- Key catalysts: unique BUY upside scenarios, max 5 ---


def test_key_catalysts_come_from_buy_verdicts_only_in_order_without_duplicates() -> None:
    verdicts = [
        make_verdict("BUY", upside_scenario="new product"),
        make_verdict("PASS", upside_scenario="ignored"),
        make_verdict("BUY", upside_scenario=""),
        make_verdict("BUY", upside_scenario="new product"),
        make_verdict("BUY", upside_scenario="buyback"),
    ]

    assert make_cio_decision(make_report(verdicts=verdicts)).key_catalysts == ["new product", "buyback"]


def test_key_catalysts_are_capped_at_five() -> None:
    verdicts = [make_verdict("BUY", upside_scenario=f"catalyst {i}") for i in range(7)]

    assert make_cio_decision(make_report(verdicts=verdicts)).key_catalysts == [f"catalyst {i}" for i in range(5)]


# --- Kill conditions: risks from lowest confidence first, unique, max 5 ---


def test_kill_conditions_start_from_the_least_confident_verdict() -> None:
    verdicts = [
        make_verdict("BUY", 90, risks=["high risk a"]),
        make_verdict("PASS", 10, risks=["low risk a", "shared"]),
        make_verdict("HOLD", 50, risks=["shared", "mid risk"]),
    ]

    decision = make_cio_decision(make_report(verdicts=verdicts))

    assert decision.kill_conditions == ["low risk a", "shared", "mid risk", "high risk a"]


def test_kill_conditions_confidence_tie_keeps_input_order() -> None:
    verdicts = [make_verdict("BUY", 50, risks=["first"]), make_verdict("PASS", 50, risks=["second"])]

    assert make_cio_decision(make_report(verdicts=verdicts)).kill_conditions == ["first", "second"]


def test_kill_conditions_are_capped_at_five() -> None:
    verdicts = [
        make_verdict("PASS", 10, risks=["r1", "r2", "r3", "r4"]),
        make_verdict("PASS", 20, risks=["r5", "r6"]),
        make_verdict("PASS", 30, risks=["r7"]),
    ]

    assert make_cio_decision(make_report(verdicts=verdicts)).kill_conditions == ["r1", "r2", "r3", "r4", "r5"]


# --- Empty and None input ---


def test_report_without_verdicts() -> None:
    decision = make_cio_decision(make_report(consensus="SPLIT", weighted_conviction=0.0, variance_score=0.0))

    assert decision.opportunity_id == OPPORTUNITY_ID
    assert decision.conviction_score == 0
    assert decision.suggested_allocation_pct == 0.0
    assert decision.risk_rating == "LOW"
    assert decision.time_horizon == "unknown"
    assert decision.key_catalysts == []
    assert decision.kill_conditions == []
    assert decision.final_verdict == "PASS"


def test_none_report_raises() -> None:
    with pytest.raises(AttributeError):
        make_cio_decision(None)  # type: ignore[arg-type]

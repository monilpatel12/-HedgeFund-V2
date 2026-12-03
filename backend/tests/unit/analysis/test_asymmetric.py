from typing import Any

import pytest

from app.analysis.asymmetric import evaluate_asymmetric
from tests.factories import make_verdict, make_verdicts

OPPORTUNITY = {"ticker": "TEST"}

NOT_ASYMMETRIC: dict[str, Any] = {
    "is_asymmetric": False,
    "catalyst_justification": None,
    "probability_score": 0.0,
    "payoff_multiple": "1x",
    "required_conditions": [],
    "risk_flags": [],
}


def buys(*values: int) -> list:
    return make_verdicts(*(("BUY", v) for v in values))


# --- Threshold: at least 3 BUY votes and average BUY confidence >= 70 ---


def test_three_buys_averaging_exactly_70_is_asymmetric() -> None:
    result = evaluate_asymmetric(buys(60, 70, 80), OPPORTUNITY)

    assert result["is_asymmetric"] is True
    assert result["probability_score"] == pytest.approx(0.70)
    assert result["payoff_multiple"] == "3x-5x"


def test_three_buys_averaging_just_under_70_is_not() -> None:
    assert evaluate_asymmetric(buys(70, 70, 69), OPPORTUNITY) == NOT_ASYMMETRIC


def test_two_buys_are_not_enough_even_with_high_confidence() -> None:
    assert evaluate_asymmetric(buys(100, 100), OPPORTUNITY) == NOT_ASYMMETRIC


def test_average_only_counts_buy_verdicts() -> None:
    verdicts = make_verdicts(("BUY", 70), ("BUY", 70), ("BUY", 70), ("PASS", 5), ("HOLD", 5), ("WAIT", 5))

    assert evaluate_asymmetric(verdicts, OPPORTUNITY)["is_asymmetric"] is True


def test_three_buys_out_of_seven_is_enough() -> None:
    # NOTE: the module docstring calls this "consensus", but 3 of 7 is a minority; the committee
    # can return PASS consensus while the asymmetric flag (and the CIO 1.5x multiplier) is set.
    verdicts = make_verdicts(
        ("BUY", 90), ("BUY", 90), ("BUY", 90), ("PASS", 90), ("PASS", 90), ("PASS", 90), ("PASS", 90)
    )

    assert evaluate_asymmetric(verdicts, OPPORTUNITY)["is_asymmetric"] is True


# --- Payoff multiple boundary at 80 ---


@pytest.mark.parametrize(
    ("values", "payoff"),
    [((80, 80, 80), "5x-10x"), ((79, 80, 80), "3x-5x"), ((100, 100, 100), "5x-10x")],
)
def test_payoff_multiple(values: tuple[int, ...], payoff: str) -> None:
    assert evaluate_asymmetric(buys(*values), OPPORTUNITY)["payoff_multiple"] == payoff


# --- Contents of an asymmetric result ---


def test_asymmetric_result_contents() -> None:
    verdicts = [
        make_verdict("BUY", 90, persona="persona_1", upside_scenario="new product", risks=["dilution"]),
        make_verdict("BUY", 80, persona="persona_2", upside_scenario="", risks=["dilution", "competition"]),
        make_verdict("BUY", 70, persona="persona_3", upside_scenario="margin expansion"),
        make_verdict("PASS", 20, persona="persona_4", upside_scenario="ignored", risks=["valuation"]),
    ]

    result = evaluate_asymmetric(verdicts, OPPORTUNITY)

    assert result == {
        "is_asymmetric": True,
        "catalyst_justification": "new product | margin expansion",
        "probability_score": pytest.approx(0.80),
        "payoff_multiple": "5x-10x",
        "required_conditions": ["new product", "margin expansion"],
        "risk_flags": ["dilution", "competition", "valuation"],
    }


def test_no_upside_scenarios_gives_empty_justification() -> None:
    result = evaluate_asymmetric(buys(90, 90, 90), OPPORTUNITY)

    assert result["catalyst_justification"] == ""
    assert result["required_conditions"] == []


# --- Empty and None input ---


def test_no_verdicts() -> None:
    assert evaluate_asymmetric([], OPPORTUNITY) == NOT_ASYMMETRIC


def test_only_non_buy_verdicts() -> None:
    verdicts = make_verdicts(("PASS", 100), ("HOLD", 100), ("WAIT", 100))

    assert evaluate_asymmetric(verdicts, OPPORTUNITY) == NOT_ASYMMETRIC


def test_opportunity_without_ticker_is_fine() -> None:
    assert evaluate_asymmetric(buys(90, 90, 90), {})["is_asymmetric"] is True


def test_none_verdicts_raise() -> None:
    with pytest.raises(TypeError):
        evaluate_asymmetric(None, OPPORTUNITY)  # type: ignore[arg-type]


def test_none_opportunity_raises() -> None:
    with pytest.raises(AttributeError):
        evaluate_asymmetric(buys(90, 90, 90), None)  # type: ignore[arg-type]

"""Every assertion that depends on the current set of 7 personas.

Phase 4 cuts the committee to 4 personas (Buffett, Cohen, Soros, Ackman). Expect this file,
and only this file, to need rewriting then.
"""

import pytest

from app.agents.data_slices import IDENTITY_KEYS, PERSONA_SLICES
from app.analysis.committee import REGIME_WEIGHTS, aggregate_committee
from tests.factories import OPPORTUNITY_ID, make_asymmetric_result, make_verdict

PERSONAS = {"buffett", "munger", "ackman", "cohen", "dalio", "soros", "druckenmiller"}

# Data keys in each persona's slice, besides ticker and detected_at (app/agents/data_slices.py).
EXPECTED_DATA_ACCESS = {
    "buffett": {"fundamentals"},
    "cohen": {"price_action", "news", "insider_trades"},
    "soros": {"macro_indicators", "price_action"},
    "ackman": {"fundamentals", "news", "insider_trades"},
    # TODO 4.3: removed with the persona.
    "munger": {"fundamentals", "news"},
    "dalio": {"price_action", "news"},
    "druckenmiller": {"news", "price_action", "macro_indicators", "insider_trades"},
}

EXPECTED_REGIME_WEIGHTS = {
    "macro": {
        "buffett": 0.7, "munger": 0.8, "ackman": 0.9, "cohen": 1.0,
        "dalio": 1.5, "soros": 1.4, "druckenmiller": 1.3,
    },
    "fundamental": {
        "buffett": 1.5, "munger": 1.4, "ackman": 1.2, "cohen": 0.8,
        "dalio": 0.9, "soros": 0.7, "druckenmiller": 0.8,
    },
    "momentum": {
        "buffett": 0.7, "munger": 0.8, "ackman": 1.0, "cohen": 1.5,
        "dalio": 1.2, "soros": 1.0, "druckenmiller": 1.1,
    },
    "chaos": {
        "buffett": 0.6, "munger": 0.7, "ackman": 0.8, "cohen": 0.9,
        "dalio": 1.3, "soros": 1.6, "druckenmiller": 1.5,
    },
    "default": dict.fromkeys(PERSONAS, 1.0),
}


def committee(*votes: tuple[str, str], opportunity: dict | None = None):
    verdicts = [make_verdict(verdict, 50, persona=persona) for persona, verdict in votes]
    return aggregate_committee(OPPORTUNITY_ID, verdicts, opportunity or {}, make_asymmetric_result())


# --- The persona set ---


def test_data_slices_know_exactly_the_seven_personas() -> None:
    assert set(PERSONA_SLICES) == PERSONAS


@pytest.mark.parametrize("regime", sorted(REGIME_WEIGHTS))
def test_every_regime_weights_exactly_the_seven_personas(regime: str) -> None:
    assert set(REGIME_WEIGHTS[regime]) == PERSONAS


def test_regimes() -> None:
    assert set(REGIME_WEIGHTS) == {"macro", "fundamental", "momentum", "chaos", "default"}


# --- Data slices ---


def test_persona_data_slices() -> None:
    assert {persona: set(keys - IDENTITY_KEYS) for persona, keys in PERSONA_SLICES.items()} == EXPECTED_DATA_ACCESS


# --- Regime weight table ---


def test_regime_weight_table() -> None:
    assert REGIME_WEIGHTS == EXPECTED_REGIME_WEIGHTS


def test_fundamental_regime_hand_calculation() -> None:
    verdicts = [make_verdict("BUY", 90, persona="buffett"), make_verdict("PASS", 30, persona="soros")]
    opportunity = {"signals": [{"signal_type": "insider_cluster"}]}

    report = aggregate_committee(OPPORTUNITY_ID, verdicts, opportunity, make_asymmetric_result())

    # (90 * 1.5 + 30 * 0.7) / (1.5 + 0.7) = 156 / 2.2
    assert report.weighted_conviction == 70.9091


# --- Consensus needs 4 votes (a majority of 7) ---


@pytest.mark.parametrize("side", ["BUY", "HOLD", "PASS"])
def test_four_of_seven_is_consensus(side: str) -> None:
    other = "PASS" if side != "PASS" else "BUY"
    report = committee(
        ("buffett", side), ("munger", side), ("ackman", side), ("cohen", side),
        ("dalio", other), ("soros", other), ("druckenmiller", other),
    )

    assert report.consensus == side
    assert report.dissent_agents == ["dalio", "soros", "druckenmiller"]


def test_unanimous_buy_has_no_dissent() -> None:
    report = committee(*[(p, "BUY") for p in sorted(PERSONAS)])

    assert report.consensus == "BUY"
    assert report.dissent_agents == []


def test_one_wait_does_not_block_a_buy_consensus() -> None:
    report = committee(
        ("buffett", "BUY"), ("munger", "BUY"), ("ackman", "BUY"), ("cohen", "BUY"),
        ("dalio", "PASS"), ("soros", "WAIT"), ("druckenmiller", "PASS"),
    )

    assert report.consensus == "BUY"
    assert report.dissent_agents == ["dalio", "soros", "druckenmiller"]


def test_three_of_seven_is_split() -> None:
    report = committee(
        ("buffett", "BUY"), ("munger", "BUY"), ("ackman", "BUY"),
        ("cohen", "PASS"), ("dalio", "PASS"), ("soros", "PASS"), ("druckenmiller", "HOLD"),
    )

    assert report.consensus == "SPLIT"
    # In a split, dissent is everyone outside the two largest sides.
    assert report.dissent_agents == ["druckenmiller"]


def test_split_dissent_tie_for_second_place_goes_to_dict_order() -> None:
    # NOTE: HOLD and PASS both have 2 votes; the tie for "top two" is broken by the order of the
    # vote_counts dict (BUY, HOLD, PASS, WAIT), so PASS voters are reported as dissent and HOLD
    # voters are not (app/analysis/committee.py:266).
    report = committee(
        ("buffett", "BUY"), ("munger", "BUY"), ("ackman", "BUY"),
        ("cohen", "PASS"), ("dalio", "PASS"), ("soros", "HOLD"), ("druckenmiller", "HOLD"),
    )

    assert report.consensus == "SPLIT"
    assert report.dissent_agents == ["cohen", "dalio"]


def test_split_with_one_wait_reports_it_as_dissent() -> None:
    report = committee(
        ("buffett", "BUY"), ("munger", "BUY"), ("ackman", "BUY"),
        ("cohen", "PASS"), ("dalio", "PASS"), ("soros", "WAIT"), ("druckenmiller", "HOLD"),
    )

    assert report.consensus == "SPLIT"
    assert report.dissent_agents == ["soros", "druckenmiller"]


def test_threshold_is_four_votes_not_a_majority_of_whoever_voted() -> None:
    # NOTE: the threshold is a fixed 4, not a share of the verdicts received. With only 4
    # verdicts (one persona failed, or the Phase 4 committee of 4) consensus needs unanimity.
    report = committee(("buffett", "BUY"), ("cohen", "BUY"), ("soros", "BUY"), ("ackman", "PASS"))

    assert report.consensus == "SPLIT"

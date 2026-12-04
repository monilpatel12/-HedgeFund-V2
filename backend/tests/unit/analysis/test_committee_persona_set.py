"""Every assertion that depends on the current set of personas (Phase 4: Buffett, Cohen, Soros,
Ackman), including the committee rules worked through for four named votes.
"""

from pathlib import Path

import pytest

from app.agents.data_slices import IDENTITY_KEYS, PERSONA_SLICES
from app.agents.loader import PERSONAS_DIR, VALID_PERSONAS, PersonaLoader
from app.analysis.committee import REGIME_WEIGHTS, aggregate_committee
from app.core.config import PERSONAS as CONFIGURED_PERSONAS
from app.routers import demo
from app.tasks import analyse_opportunity as ao
from tests.factories import OPPORTUNITY_ID, make_asymmetric_result, make_verdict

PERSONAS = {"buffett", "cohen", "soros", "ackman"}

# Data keys in each persona's slice, besides ticker and detected_at (app/agents/data_slices.py).
EXPECTED_DATA_ACCESS = {
    "buffett": {"fundamentals"},
    "cohen": {"price_action", "news", "insider_trades"},
    "soros": {"macro_indicators", "price_action"},
    "ackman": {"fundamentals", "news", "insider_trades"},
}

EXPECTED_REGIME_WEIGHTS = {
    "macro": {"buffett": 0.7, "ackman": 0.9, "cohen": 1.0, "soros": 1.4},
    "fundamental": {"buffett": 1.5, "ackman": 1.2, "cohen": 0.8, "soros": 0.7},
    "momentum": {"buffett": 0.7, "ackman": 1.0, "cohen": 1.5, "soros": 1.0},
    "chaos": {"buffett": 0.6, "ackman": 0.8, "cohen": 0.9, "soros": 1.6},
    "default": dict.fromkeys(PERSONAS, 1.0),
}


def committee(*votes: tuple[str, str], opportunity: dict | None = None):
    verdicts = [make_verdict(verdict, 50, persona=persona) for persona, verdict in votes]
    return aggregate_committee(OPPORTUNITY_ID, verdicts, opportunity or {}, make_asymmetric_result())


# --- The persona set ---


def test_the_configured_personas_are_exactly_buffett_cohen_soros_ackman() -> None:
    assert CONFIGURED_PERSONAS == ("buffett", "cohen", "soros", "ackman")


def test_fan_out_loader_and_demo_use_the_configured_personas() -> None:
    assert list(CONFIGURED_PERSONAS) == ao.AGENTS
    assert ao.AGENT_COUNT == 4
    assert set(VALID_PERSONAS) == PERSONAS
    assert list(CONFIGURED_PERSONAS) == demo.PERSONAS
    assert set(demo.PERSONA_STYLES) == PERSONAS


def test_there_is_one_prompt_file_per_persona_and_no_other() -> None:
    assert {path.stem for path in Path(PERSONAS_DIR).glob("*.md")} == PERSONAS
    assert PersonaLoader().list_personas() == sorted(PERSONAS)


@pytest.mark.parametrize("persona", sorted(PERSONAS))
def test_each_prompt_has_a_bumped_version_header(persona: str) -> None:
    assert PersonaLoader().load_persona(persona).splitlines()[1] == "# Version: 1.1.0"


def test_data_slices_cover_exactly_the_personas() -> None:
    assert set(PERSONA_SLICES) == PERSONAS


@pytest.mark.parametrize("regime", sorted(REGIME_WEIGHTS))
def test_every_regime_weights_exactly_the_personas(regime: str) -> None:
    assert set(REGIME_WEIGHTS[regime]) == PERSONAS


def test_regimes() -> None:
    assert set(REGIME_WEIGHTS) == {"macro", "fundamental", "momentum", "chaos", "default"}


def test_default_quorum_is_three_of_four(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERSONA_MIN_QUORUM", raising=False)
    from app.core.config import get_settings

    get_settings.cache_clear()

    assert get_settings().persona_min_quorum == 3
    assert ao.min_quorum() == 3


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

    # (90 * 1.5 - 30 * 0.7) / (1.5 + 0.7) = 114 / 2.2: the PASS vote subtracts.
    assert report.weighted_conviction == 51.8182


# --- Consensus with 4 personas: a strict majority of the verdicts received ---


@pytest.mark.parametrize("side", ["BUY", "HOLD", "PASS"])
def test_unanimous_four_is_consensus(side: str) -> None:
    report = committee(*[(p, side) for p in sorted(PERSONAS)])

    assert report.consensus == side
    assert report.dissent_agents == []


def test_three_of_four_is_a_majority() -> None:
    report = committee(("buffett", "BUY"), ("cohen", "BUY"), ("soros", "BUY"), ("ackman", "PASS"))

    assert report.consensus == "BUY"
    assert report.dissent_agents == ["ackman"]


def test_two_two_is_split_with_no_dissent() -> None:
    report = committee(("buffett", "BUY"), ("cohen", "PASS"), ("soros", "PASS"), ("ackman", "BUY"))

    assert report.consensus == "SPLIT"
    assert report.dissent_agents == []
    assert report.weighted_conviction == 0.0  # equal confidence and weight: BUY and PASS cancel


def test_partial_committee_of_three_uses_a_majority_of_three() -> None:
    report = committee(("buffett", "BUY"), ("cohen", "BUY"), ("ackman", "PASS"))

    assert report.consensus == "BUY"
    assert report.dissent_agents == ["ackman"]


def test_partial_committee_of_three_without_a_majority_is_split() -> None:
    report = committee(("buffett", "BUY"), ("cohen", "HOLD"), ("ackman", "PASS"))

    assert report.consensus == "SPLIT"
    # All tie on 1 vote and 50 confidence: the fixed order keeps BUY and HOLD.
    assert report.dissent_agents == ["ackman"]


def test_split_tie_for_second_place_uses_the_fixed_order_at_equal_confidence() -> None:
    # Four sides with 1 vote and 50 confidence each: BUY, HOLD, PASS, WAIT order keeps BUY and HOLD.
    report = committee(("buffett", "BUY"), ("cohen", "HOLD"), ("soros", "WAIT"), ("ackman", "PASS"))

    assert report.consensus == "SPLIT"
    assert report.dissent_agents == ["soros", "ackman"]


def test_split_tie_for_second_place_goes_to_higher_confidence_first() -> None:
    verdicts = [
        make_verdict("BUY", 50, persona="buffett"),
        make_verdict("HOLD", 50, persona="cohen"),
        make_verdict("WAIT", 90, persona="soros"),
        make_verdict("PASS", 60, persona="ackman"),
    ]

    report = aggregate_committee(OPPORTUNITY_ID, verdicts, {}, make_asymmetric_result())

    # WAIT (90) and PASS (60) outrank BUY and HOLD (50 each).
    assert report.dissent_agents == ["buffett", "cohen"]


def test_one_wait_among_three_pass_is_a_pass_majority() -> None:
    report = committee(("buffett", "PASS"), ("cohen", "PASS"), ("soros", "WAIT"), ("ackman", "PASS"))

    assert report.consensus == "PASS"
    assert report.dissent_agents == ["soros"]
    assert report.weighted_conviction == 0.0

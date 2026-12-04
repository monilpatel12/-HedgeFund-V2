"""Every assertion that depends on the current set of personas (Phase 4: Buffett, Cohen, Soros,
Ackman). Committee behaviour is recorded as it is; prompt 4.4 fixes the math (see # NOTE: lines).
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

    # (90 * 1.5 + 30 * 0.7) / (1.5 + 0.7) = 156 / 2.2
    assert report.weighted_conviction == 70.9091


# --- Consensus with 4 personas (threshold is still a fixed 4 votes) ---


@pytest.mark.parametrize("side", ["BUY", "HOLD", "PASS"])
def test_unanimous_four_is_consensus(side: str) -> None:
    report = committee(*[(p, side) for p in sorted(PERSONAS)])

    assert report.consensus == side
    assert report.dissent_agents == []


def test_three_of_four_is_split() -> None:
    # NOTE: the threshold is a fixed 4 votes, not a majority of the verdicts received, so with
    # 4 personas only unanimity is consensus. Prompt 4.4 changes this.
    report = committee(("buffett", "BUY"), ("cohen", "BUY"), ("soros", "BUY"), ("ackman", "PASS"))

    assert report.consensus == "SPLIT"
    # In a split, dissent is everyone outside the two largest sides.
    assert report.dissent_agents == []


def test_split_dissent_tie_for_second_place_goes_to_dict_order() -> None:
    # NOTE: HOLD, PASS and WAIT tie on 1 vote each; the tie for "top two" is broken by the order of
    # the vote_counts dict (BUY, HOLD, PASS, WAIT), so PASS and WAIT voters are dissent and the HOLD
    # voter is not.
    report = committee(("buffett", "BUY"), ("cohen", "HOLD"), ("soros", "WAIT"), ("ackman", "PASS"))

    assert report.consensus == "SPLIT"
    assert report.dissent_agents == ["soros", "ackman"]


def test_one_wait_is_not_a_wait_consensus() -> None:
    # NOTE: WAIT consensus needs 2 or more WAIT votes, but only Soros's prompt offers WAIT, so with
    # these 4 personas the WAIT rule cannot fire. Prompt 4.4 revisits it.
    report = committee(("buffett", "PASS"), ("cohen", "PASS"), ("soros", "WAIT"), ("ackman", "PASS"))

    assert report.consensus == "SPLIT"
    assert report.dissent_agents == []

import json
from typing import Any

import pytest

from app.agents.data_slices import IDENTITY_KEYS, PERSONA_SLICES, persona_input, slice_for
from app.agents.loader import PersonaLoader

DATA_KEYS = {"fundamentals", "price_action", "news", "insider_trades", "macro_indicators"}
PERSONAS = sorted(PERSONA_SLICES)


def full_context() -> dict[str, Any]:
    """Every top-level key the real data context has (see analyse_opportunity._restructure_for_partitioner)."""
    return {
        "fundamentals": [{"pe_ratio": 20.0, "debt_to_equity": 0.4}],
        "price_action": [{"signal_type": "volume_spike", "score": 0.8}, {"close": 101.0, "volume": 1_000}],
        "news": [{"headline": "Company beats estimates", "summary": "Revenue up."}],
        "insider_trades": [{"insider_name": "A. Insider", "shares": 1000}],
        "macro_indicators": [{"vix": 18.0, "sector_momentum_signals": []}],
        "ticker": "TEST",
        "composite_score": 0.72,
        "detected_at": "2026-12-04T15:00:00+00:00",
    }


# --- The slices ---


@pytest.mark.parametrize("persona", PERSONAS)
def test_every_slice_is_identity_plus_known_data_keys(persona: str) -> None:
    allowed = PERSONA_SLICES[persona]

    assert allowed >= IDENTITY_KEYS
    assert allowed - IDENTITY_KEYS
    assert allowed - IDENTITY_KEYS <= DATA_KEYS


def test_identity_is_ticker_and_detected_at() -> None:
    assert sorted(IDENTITY_KEYS) == ["detected_at", "ticker"]


@pytest.mark.parametrize("persona", PERSONAS)
def test_composite_score_is_in_no_slice(persona: str) -> None:
    assert "composite_score" not in PERSONA_SLICES[persona]


def test_buffett_sees_fundamentals_only() -> None:
    assert PERSONA_SLICES["buffett"] - IDENTITY_KEYS == {"fundamentals"}


def test_cohen_sees_price_news_and_insider_but_no_fundamentals() -> None:
    assert PERSONA_SLICES["cohen"] - IDENTITY_KEYS == {"price_action", "news", "insider_trades"}


def test_soros_sees_macro_and_price_but_no_fundamentals_or_company_news() -> None:
    assert PERSONA_SLICES["soros"] - IDENTITY_KEYS == {"macro_indicators", "price_action"}


def test_ackman_sees_fundamentals_news_and_insider() -> None:
    assert PERSONA_SLICES["ackman"] - IDENTITY_KEYS == {"fundamentals", "news", "insider_trades"}


def test_slice_for_unknown_persona_raises() -> None:
    with pytest.raises(ValueError, match="Unknown persona 'not_a_persona'"):
        slice_for("not_a_persona")


# --- persona_input ---


@pytest.mark.parametrize("persona", PERSONAS)
def test_persona_input_keeps_exactly_the_slice(persona: str) -> None:
    assert set(persona_input(persona, full_context())) == PERSONA_SLICES[persona]


@pytest.mark.parametrize("persona", PERSONAS)
def test_unknown_keys_reach_no_persona(persona: str) -> None:
    context = {**full_context(), "analyst_notes": "x", "fundamentals_v2": [{}]}

    result = persona_input(persona, context)

    assert "analyst_notes" not in result
    assert "fundamentals_v2" not in result
    assert "composite_score" not in result


def test_values_are_passed_through_unchanged() -> None:
    context = full_context()

    assert persona_input("buffett", context)["fundamentals"] is context["fundamentals"]


def test_missing_keys_are_simply_absent() -> None:
    assert persona_input("cohen", {"ticker": "TEST"}) == {"ticker": "TEST"}


def test_empty_context_gives_empty_input() -> None:
    assert persona_input("buffett", {}) == {}


def test_persona_input_does_not_mutate_its_input() -> None:
    context = full_context()
    before = json.dumps(context, sort_keys=True)

    persona_input("buffett", context)

    assert json.dumps(context, sort_keys=True) == before


def test_persona_input_for_unknown_persona_raises() -> None:
    with pytest.raises(ValueError, match="Unknown persona"):
        persona_input("not_a_persona", full_context())


# --- render_persona applies the slice ---


def _rendered_context(persona: str, context: dict[str, Any]) -> dict[str, Any]:
    prompt = PersonaLoader().render_persona(persona, context)
    start = prompt.index("```json\n", prompt.index("## DATA CONTEXT")) + len("```json\n")
    return json.loads(prompt[start:prompt.index("\n```", start)])


@pytest.mark.parametrize("persona", PERSONAS)
def test_render_persona_renders_only_the_slice(persona: str) -> None:
    assert set(_rendered_context(persona, {**full_context(), "analyst_notes": "x"})) == PERSONA_SLICES[persona]


def test_render_persona_normalises_the_name_before_slicing() -> None:
    assert set(_rendered_context(" Buffett ", full_context())) == PERSONA_SLICES["buffett"]

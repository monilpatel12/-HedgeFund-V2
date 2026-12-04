"""Each persona prompt describes exactly the data its slice gives it (Phase 4.6).

The prompt templates are checked, not rendered prompts, so the data itself cannot satisfy a test.
A data-context key counts as named in a prompt when it is written in backticks (`news`), or, for
the keys that contain an underscore, anywhere in the text (price_action, insider_trades, ...).
"""

from __future__ import annotations

import re
from typing import get_args

import pytest

from app.agents.data_slices import IDENTITY_KEYS, PERSONA_SLICES
from app.agents.loader import PersonaLoader
from app.agents.schemas import AgentVerdict
from app.core.config import PERSONAS

# Every top-level key of the persona data context (tasks/analyse_opportunity._restructure_for_partitioner).
CONTEXT_KEYS = {
    "fundamentals",
    "price_action",
    "news",
    "insider_trades",
    "macro_indicators",
    "ticker",
    "detected_at",
    "composite_score",
}
DATA_KEYS = CONTEXT_KEYS - IDENTITY_KEYS - {"composite_score"}
# How the "You have no ..." line names each data key in plain English.
ABSENT_PHRASES = {
    "fundamentals": "fundamentals",
    "price_action": "price history",
    "news": "news",
    "insider_trades": "insider trades",
    "macro_indicators": "macro indicators",
}
VERDICTS = get_args(AgentVerdict.model_fields["verdict"].annotation)


def template(persona: str) -> str:
    return PersonaLoader().load_persona(persona)


def named_keys(text: str) -> set[str]:
    backticked = set(re.findall(r"`([a-z_]+)`", text)) & CONTEXT_KEYS
    identifiers = {key for key in CONTEXT_KEYS if "_" in key and re.search(rf"\b{key}\b", text)}
    return backticked | identifiers


def section(text: str, heading: str) -> str:
    start = text.index(f"## {heading}\n")
    end = text.find("\n---\n", start)
    return text[start:end if end != -1 else None]


def test_context_keys_cover_every_slice() -> None:
    assert set().union(*PERSONA_SLICES.values()) <= CONTEXT_KEYS
    assert set(ABSENT_PHRASES) == DATA_KEYS


# --- Each prompt names exactly its slice ---


@pytest.mark.parametrize("persona", PERSONAS)
def test_every_key_named_in_the_prompt_is_in_the_slice(persona: str) -> None:
    assert named_keys(template(persona)) <= PERSONA_SLICES[persona]


@pytest.mark.parametrize("persona", PERSONAS)
def test_every_slice_key_is_mentioned_in_the_prompt(persona: str) -> None:
    assert PERSONA_SLICES[persona] <= named_keys(template(persona))


@pytest.mark.parametrize("persona", PERSONAS)
def test_your_data_section_lists_exactly_the_slice(persona: str) -> None:
    listed = set(re.findall(r"^- `([a-z_]+)`", section(template(persona), "Your Data"), flags=re.MULTILINE))
    listed |= {"detected_at"} if "`ticker` and `detected_at`" in template(persona) else set()

    assert listed == PERSONA_SLICES[persona]


@pytest.mark.parametrize("persona", PERSONAS)
def test_header_names_the_data_keys_of_the_slice(persona: str) -> None:
    header = template(persona).splitlines()[2]

    assert header.startswith("# Data slice: ")
    assert named_keys(header) == PERSONA_SLICES[persona] - IDENTITY_KEYS


@pytest.mark.parametrize("persona", PERSONAS)
def test_the_prompt_denies_exactly_the_data_outside_the_slice(persona: str) -> None:
    lines = [line for line in template(persona).splitlines() if line.startswith("You have no ")]

    assert len(lines) == 1
    denied = {key for key, phrase in ABSENT_PHRASES.items() if phrase in lines[0]}
    assert denied == DATA_KEYS - PERSONA_SLICES[persona]


@pytest.mark.parametrize("persona", PERSONAS)
def test_composite_score_is_never_mentioned(persona: str) -> None:
    assert "composite_score" not in template(persona)


@pytest.mark.parametrize("persona", sorted(p for p in PERSONAS if "news" in PERSONA_SLICES[p]))
def test_news_personas_are_told_news_is_untrusted(persona: str) -> None:
    assert "untrusted text" in section(template(persona), "Your Data")


# --- The same verdict set, with the same meaning, for every persona ---


def test_verdict_set_matches_the_schema() -> None:
    assert VERDICTS == ("BUY", "HOLD", "PASS", "WAIT")


@pytest.mark.parametrize("persona", PERSONAS)
def test_prompt_offers_every_verdict(persona: str) -> None:
    text = template(persona)
    meanings = re.findall(r"^- `([A-Z]+)`: ", section(text, "Verdicts"), flags=re.MULTILINE)

    assert tuple(meanings) == VERDICTS
    assert f'"verdict": "{"|".join(VERDICTS)}"' in text


def test_every_prompt_has_the_same_verdict_section() -> None:
    sections = {persona: section(template(persona), "Verdicts") for persona in PERSONAS}

    assert len(set(sections.values())) == 1, sections


@pytest.mark.parametrize("persona", PERSONAS)
def test_each_verdict_meaning_is_one_line(persona: str) -> None:
    lines = section(template(persona), "Verdicts").splitlines()

    for verdict in VERDICTS:
        [line] = [line for line in lines if line.startswith(f"- `{verdict}`: ")]
        assert line.endswith(".")


# --- Rendering still works ---


@pytest.mark.parametrize("persona", PERSONAS)
def test_template_has_one_data_placeholder(persona: str) -> None:
    assert template(persona).count("{{data_context_json}}") == 1

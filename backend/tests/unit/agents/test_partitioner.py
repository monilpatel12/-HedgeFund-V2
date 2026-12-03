from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import BaseModel

from app.agents.partitioner import PERSONA_DATA_ACCESS, DataPartitioner
from app.schemas.financial import FinancialSnapshot

ALL_DATA_TYPES = {"fundamentals", "price_action", "news", "insider_trades", "macro_indicators"}
PERSONAS = sorted(PERSONA_DATA_ACCESS)


def full_data() -> dict[str, Any]:
    """One entry per data type, shaped like analyse_opportunity._restructure_for_partitioner output."""
    return {
        "fundamentals": [{"pe_ratio": 20.0}],
        "price_action": [{"signal_type": "volume_spike", "score": 0.8}],
        "news": [{"headline": "Company beats estimates"}],
        "insider_trades": [{"insider_name": "A. Insider", "shares": 1000}],
        "macro_indicators": [{"vix": 18.0}],
    }


@pytest.fixture
def partitioner() -> DataPartitioner:
    return DataPartitioner()


# --- Taxonomy and access matrix shape ---


def test_taxonomy_has_five_data_types() -> None:
    assert ALL_DATA_TYPES == DataPartitioner._ALL_DATA_TYPES


@pytest.mark.parametrize("persona", PERSONAS)
def test_every_persona_has_a_nonempty_subset_of_the_taxonomy(persona: str) -> None:
    allowed = PERSONA_DATA_ACCESS[persona]

    assert allowed
    assert allowed <= ALL_DATA_TYPES


# --- get_allowed_types ---


@pytest.mark.parametrize("persona", PERSONAS)
def test_get_allowed_types_returns_the_matrix_entry(partitioner: DataPartitioner, persona: str) -> None:
    assert partitioner.get_allowed_types(persona) == PERSONA_DATA_ACCESS[persona]


def test_persona_name_is_case_and_whitespace_insensitive(partitioner: DataPartitioner) -> None:
    persona = PERSONAS[0]

    assert partitioner.get_allowed_types(f"  {persona.upper()} ") == PERSONA_DATA_ACCESS[persona]


@pytest.mark.parametrize("name", ["not_a_persona", "", "   "])
def test_unknown_persona_raises_value_error(partitioner: DataPartitioner, name: str) -> None:
    with pytest.raises(ValueError, match="Unknown persona"):
        partitioner.get_allowed_types(name)


# --- partition_raw (the path used in production by llm/wrapper.py) ---


@pytest.mark.parametrize("persona", PERSONAS)
def test_partition_raw_keeps_exactly_the_allowed_data_types(partitioner: DataPartitioner, persona: str) -> None:
    result = partitioner.partition_raw(persona, full_data())

    assert set(result) == PERSONA_DATA_ACCESS[persona]
    for data_type in PERSONA_DATA_ACCESS[persona]:
        assert result[data_type] == full_data()[data_type]


@pytest.mark.parametrize("persona", PERSONAS)
def test_partition_raw_passes_non_taxonomy_keys_to_every_persona(partitioner: DataPartitioner, persona: str) -> None:
    # NOTE: the partitioner removes only known restricted keys (a denylist). Any other key reaches
    # every persona, including composite_score, which is computed from all signal types, and a
    # misspelled data-type key such as "insider_trade".
    data = {**full_data(), "ticker": "TEST", "composite_score": 0.7, "insider_trade": [{"shares": 5}]}

    result = partitioner.partition_raw(persona, data)

    assert result["ticker"] == "TEST"
    assert result["composite_score"] == 0.7
    assert result["insider_trade"] == [{"shares": 5}]


def test_partition_raw_with_empty_data_returns_empty(partitioner: DataPartitioner) -> None:
    assert partitioner.partition_raw(PERSONAS[0], {}) == {}


def test_partition_raw_with_none_data_raises(partitioner: DataPartitioner) -> None:
    with pytest.raises(AttributeError):
        partitioner.partition_raw(PERSONAS[0], None)  # type: ignore[arg-type]


def test_partition_raw_does_not_mutate_input(partitioner: DataPartitioner) -> None:
    data = full_data()

    partitioner.partition_raw(PERSONAS[0], data)

    assert data == full_data()


def test_partition_raw_rejects_unknown_persona(partitioner: DataPartitioner) -> None:
    with pytest.raises(ValueError, match="Unknown persona"):
        partitioner.partition_raw("not_a_persona", full_data())


# --- partition_for_persona ---


class _KeyedSnapshot(BaseModel):
    ticker: str
    fundamentals: dict[str, Any]
    price_action: dict[str, Any]
    news: dict[str, Any]
    insider_trades: dict[str, Any]
    macro_indicators: dict[str, Any]


class _PydanticV1Style:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def dict(self) -> dict[str, Any]:
        return dict(self._data)


def _keyed_snapshot_data() -> dict[str, Any]:
    return {"ticker": "TEST", **{data_type: {"value": data_type} for data_type in sorted(ALL_DATA_TYPES)}}


@pytest.mark.parametrize("persona", PERSONAS)
@pytest.mark.parametrize(
    "make_snapshot",
    [dict, lambda d: _KeyedSnapshot(**d), _PydanticV1Style],
    ids=["dict", "pydantic_v2", "pydantic_v1_style"],
)
def test_partition_for_persona_filters_each_snapshot(
    partitioner: DataPartitioner, persona: str, make_snapshot: Any
) -> None:
    snapshots = [make_snapshot(_keyed_snapshot_data()), make_snapshot(_keyed_snapshot_data())]

    result = partitioner.partition_for_persona(persona, snapshots)

    allowed = PERSONA_DATA_ACCESS[persona]
    assert result["persona"] == persona
    assert result["allowed_data_types"] == sorted(allowed)
    assert len(result["snapshots"]) == 2
    for snap in result["snapshots"]:
        assert set(snap) == allowed | {"ticker"}


def test_partition_for_persona_with_no_snapshots(partitioner: DataPartitioner) -> None:
    result = partitioner.partition_for_persona(PERSONAS[0], [])

    assert result["snapshots"] == []


def test_partition_for_persona_with_none_snapshots_raises(partitioner: DataPartitioner) -> None:
    with pytest.raises(TypeError):
        partitioner.partition_for_persona(PERSONAS[0], None)  # type: ignore[arg-type]


def test_partition_for_persona_echoes_the_raw_persona_name(partitioner: DataPartitioner) -> None:
    raw_name = f" {PERSONAS[0].upper()} "

    assert partitioner.partition_for_persona(raw_name, [])["persona"] == raw_name


@pytest.mark.parametrize("persona", PERSONAS)
def test_partition_for_persona_does_not_filter_real_financial_snapshots(
    partitioner: DataPartitioner, persona: str
) -> None:
    # NOTE: FinancialSnapshot is flat (headline, insider_name, pe_ratio, ... plus a data_type field),
    # so none of its keys match the taxonomy and nothing is removed: every persona sees every field.
    # Only partition_raw is used in production today, so this is latent.
    news = FinancialSnapshot(
        ticker="TEST",
        timestamp=datetime(2026, 1, 2, tzinfo=UTC),
        data_type="news",
        source="test",
        headline="Insider buys shares",
    )
    insider = FinancialSnapshot(
        ticker="TEST",
        timestamp=datetime(2026, 1, 2, tzinfo=UTC),
        data_type="insider_trade",
        source="test",
        insider_name="A. Insider",
    )

    result = partitioner.partition_for_persona(persona, [news, insider])

    assert result["snapshots"] == [news.model_dump(), insider.model_dump()]

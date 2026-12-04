"""The insider_cluster and news_catalyst queries hold only bind parameters, never pasted values.

These run without a database: a recording session captures the SQL text and its parameters.
Behavior against real rows is covered by tests/db/detectors (needs TEST_DATABASE_URL).
"""
from collections.abc import Callable
from types import ModuleType
from typing import Any

from app.signals.detectors import insider_cluster, news_catalyst


class RecordingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: Any, params: dict[str, Any]) -> "RecordingSession":
        self.calls.append((str(statement), params))
        return self

    def fetchone(self) -> None:
        return None


def test_insider_cluster_binds_the_window_and_the_cluster_size() -> None:
    session = RecordingSession()

    assert insider_cluster.detect_insider_cluster(session, "SMR") is None  # type: ignore[arg-type]

    sql, params = session.calls[0]
    assert ":window_days * INTERVAL '1 day'" in sql
    assert f"'{insider_cluster.INSIDER_CLUSTER_WINDOW_DAYS} days'" not in sql
    assert params == {
        "ticker": "SMR",
        "min_insiders": insider_cluster.MIN_INSIDER_CLUSTER_SIZE,
        "window_days": insider_cluster.INSIDER_CLUSTER_WINDOW_DAYS,
    }


def test_news_catalyst_binds_one_pattern_per_keyword() -> None:
    session = RecordingSession()

    assert news_catalyst.detect_news_catalyst(session, "SMR") is None  # type: ignore[arg-type]

    sql, params = session.calls[0]
    keywords = news_catalyst.NEWS_CATALYST_KEYWORDS
    assert params["ticker"] == "SMR"
    assert [params[f"kw_{i}"] for i in range(len(keywords))] == [f"%{kw}%" for kw in keywords]
    for i in range(len(keywords)):
        assert f"headline ILIKE :kw_{i}" in sql
    assert "'%" not in sql


def test_news_keyword_with_a_quote_stays_out_of_the_sql(reload_with_env: Callable[..., ModuleType]) -> None:
    reloaded = reload_with_env(news_catalyst, NEWS_CATALYST_KEYWORDS="o'neil,100%")
    session = RecordingSession()

    reloaded.detect_news_catalyst(session, "SMR")

    sql, params = session.calls[0]
    assert "o'neil" not in sql
    assert (params["kw_0"], params["kw_1"]) == ("%o'neil%", "%100%%")


def test_no_keywords_matches_nothing(reload_with_env: Callable[..., ModuleType]) -> None:
    reloaded = reload_with_env(news_catalyst, NEWS_CATALYST_KEYWORDS=" , ")
    session = RecordingSession()

    reloaded.detect_news_catalyst(session, "SMR")

    sql, params = session.calls[0]
    assert "AND (FALSE)" in sql
    assert params == {"ticker": "SMR"}

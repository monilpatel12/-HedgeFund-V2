from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import InsiderTrade
from app.signals.detectors.insider_cluster import (
    INSIDER_CLUSTER_WINDOW_DAYS,
    MIN_INSIDER_CLUSTER_SIZE,
    detect_insider_cluster,
)
from tests.factories import insert_rows, insider_row

pytestmark = pytest.mark.db

TICKER = "AAA"
OTHER = "BBB"


def buys(session: Session, ticker: str, now: datetime, *names: str | None, days_ago: float = 1) -> None:
    # insider_trades has primary key (timestamp, ticker), so every row needs its own timestamp.
    rows = [
        insider_row(ticker, now - timedelta(days=days_ago, minutes=i), name, shares=1_000 * (i + 1))
        for i, name in enumerate(names)
    ]
    insert_rows(session, InsiderTrade, rows)


def test_default_settings() -> None:
    settings = get_settings()
    assert MIN_INSIDER_CLUSTER_SIZE == settings.min_insider_cluster_size == 2
    assert INSIDER_CLUSTER_WINDOW_DAYS == settings.insider_cluster_window_days == 30


# --- Triggers ---


def test_two_distinct_buyers_trigger(db_session: Session, db_now: datetime) -> None:
    buys(db_session, TICKER, db_now, "Alice", "Bob")

    signal = detect_insider_cluster(db_session, TICKER)

    assert signal is not None
    assert signal["signal_type"] == "insider_cluster"
    assert signal["ticker"] == TICKER
    assert signal["score"] == 0.5
    assert signal["detail"]["unique_buyers"] == 2
    assert signal["detail"]["total_shares_bought"] == 3_000
    assert signal["detail"]["window_days"] == 30
    assert signal["detail"]["min_cluster_size"] == 2


@pytest.mark.parametrize(
    ("names", "score"),
    [(("A", "B", "C"), 0.75), (("A", "B", "C", "D"), 1.0), (tuple("ABCDEF"), 1.0)],
)
def test_score_scales_with_buyers_and_caps_at_four(
    db_session: Session, db_now: datetime, names: tuple[str, ...], score: float
) -> None:
    buys(db_session, TICKER, db_now, *names)

    signal = detect_insider_cluster(db_session, TICKER)

    assert signal is not None
    assert signal["score"] == score


def test_first_and_last_buy_timestamps(db_session: Session, db_now: datetime) -> None:
    insert_rows(
        db_session,
        InsiderTrade,
        [
            insider_row(TICKER, db_now - timedelta(days=10), "Alice"),
            insider_row(TICKER, db_now - timedelta(days=2), "Bob"),
        ],
    )

    signal = detect_insider_cluster(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["first_buy"] == str(db_now - timedelta(days=10))
    assert signal["detail"]["last_buy"] == str(db_now - timedelta(days=2))


# --- Does not trigger, and exactly at the minimum cluster size ---


def test_no_trades(db_session: Session) -> None:
    assert detect_insider_cluster(db_session, TICKER) is None


def test_one_buyer_is_below_the_minimum(db_session: Session, db_now: datetime) -> None:
    buys(db_session, TICKER, db_now, "Alice")

    assert detect_insider_cluster(db_session, TICKER) is None


def test_same_insider_buying_twice_counts_once(db_session: Session, db_now: datetime) -> None:
    buys(db_session, TICKER, db_now, "Alice", "Alice", "Alice")

    assert detect_insider_cluster(db_session, TICKER) is None


def test_sells_are_ignored(db_session: Session, db_now: datetime) -> None:
    insert_rows(
        db_session,
        InsiderTrade,
        [
            insider_row(TICKER, db_now - timedelta(days=1), "Alice"),
            insider_row(TICKER, db_now - timedelta(days=2), "Bob", trade_type="sell"),
            insider_row(TICKER, db_now - timedelta(days=3), "Carol", trade_type="sell"),
        ],
    )

    assert detect_insider_cluster(db_session, TICKER) is None


def test_trade_type_match_is_case_sensitive(db_session: Session, db_now: datetime) -> None:
    # The yfinance and FMP connectors write lowercase "buy", so this only matters for other sources.
    insert_rows(
        db_session,
        InsiderTrade,
        [
            insider_row(TICKER, db_now - timedelta(days=1), "Alice"),
            insider_row(TICKER, db_now - timedelta(days=2), "Bob", trade_type="BUY"),
        ],
    )

    assert detect_insider_cluster(db_session, TICKER) is None


def test_buyers_without_a_name_are_not_counted(db_session: Session, db_now: datetime) -> None:
    buys(db_session, TICKER, db_now, "Alice", None, None)

    assert detect_insider_cluster(db_session, TICKER) is None


# --- Window edges (not enough recent history) ---


def test_buy_exactly_30_days_ago_is_in_the_window(db_session: Session, db_now: datetime) -> None:
    insert_rows(
        db_session,
        InsiderTrade,
        [
            insider_row(TICKER, db_now - timedelta(days=30), "Alice"),
            insider_row(TICKER, db_now - timedelta(days=1), "Bob"),
        ],
    )

    assert detect_insider_cluster(db_session, TICKER) is not None


def test_buy_older_than_30_days_is_outside_the_window(db_session: Session, db_now: datetime) -> None:
    insert_rows(
        db_session,
        InsiderTrade,
        [
            insider_row(TICKER, db_now - timedelta(days=30, seconds=1), "Alice"),
            insider_row(TICKER, db_now - timedelta(days=1), "Bob"),
        ],
    )

    assert detect_insider_cluster(db_session, TICKER) is None


# --- Other tickers ---


def test_other_tickers_buyers_are_not_counted(db_session: Session, db_now: datetime) -> None:
    buys(db_session, TICKER, db_now, "Alice")
    buys(db_session, OTHER, db_now, "Bob", "Carol", "Dave")

    assert detect_insider_cluster(db_session, TICKER) is None
    other = detect_insider_cluster(db_session, OTHER)
    assert other is not None
    assert other["detail"]["unique_buyers"] == 3


def test_shares_are_summed_per_ticker(db_session: Session, db_now: datetime) -> None:
    buys(db_session, TICKER, db_now, "Alice", "Bob")
    buys(db_session, OTHER, db_now, "Alice", "Bob", "Carol")

    signal = detect_insider_cluster(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["total_shares_bought"] == 3_000

from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import PriceOHLCV
from app.signals.detectors.price_breakout import GAP_THRESHOLD, detect_price_breakout
from tests.factories import insert_rows, price_rows

pytestmark = pytest.mark.db

TICKER = "AAA"
OTHER = "BBB"

# 20 prior closes between 100 and 110: 20-day high 110, low 100.
RANGE_20D = [100, 105, 102, 110, 104, 101, 103, 106, 108, 107] * 2


@pytest.fixture
def chunk(db_session: Session, db_now: datetime) -> tuple[datetime, datetime]:
    """(start, end) of the price_ohlcv chunk that holds NOW() in this test's transaction."""
    insert_rows(db_session, PriceOHLCV, price_rows("ZZPROBE", db_now, closes=[1]))
    start, end = db_session.execute(
        text(
            "SELECT range_start, range_end FROM timescaledb_information.chunks "
            "WHERE hypertable_name = 'price_ohlcv' AND range_start <= :ts AND range_end > :ts"
        ),
        {"ts": db_now},
    ).one()
    return start, end


def add_closes(session: Session, ticker: str, end: datetime, closes: list[float | str]) -> None:
    """One close per day, the last one at ``end``."""
    insert_rows(session, PriceOHLCV, price_rows(ticker, end, closes=closes))


def breakout_type(session: Session, ticker: str = TICKER) -> str | None:
    signal = detect_price_breakout(session, ticker)
    return None if signal is None else signal["detail"]["breakout_type"]


def test_default_gap_threshold() -> None:
    assert GAP_THRESHOLD == get_settings().gap_threshold == 0.03


# --- Triggers ---


def test_breakout_up(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D, 111])

    signal = detect_price_breakout(db_session, TICKER)

    assert signal is not None
    assert signal["signal_type"] == "price_breakout"
    assert signal["ticker"] == TICKER
    assert signal["score"] == 0.8
    assert signal["detail"]["breakout_type"] == "breakout_up"
    assert signal["detail"]["close"] == 111.0
    assert signal["detail"]["high_20d"] == 110.0
    assert signal["detail"]["low_20d"] == 100.0
    assert signal["detail"]["prev_close"] == 107.0
    assert signal["detail"]["gap_threshold"] == GAP_THRESHOLD


def test_breakout_down(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D, 99])

    signal = detect_price_breakout(db_session, TICKER)

    assert signal is not None
    assert signal["score"] == 0.8
    assert signal["detail"]["breakout_type"] == "breakout_down"


def test_gap_up_inside_the_range(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 100, 104])

    signal = detect_price_breakout(db_session, TICKER)

    assert signal is not None
    assert signal["score"] == 0.6
    assert signal["detail"]["breakout_type"] == "gap_up"


def test_gap_down_inside_the_range(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 108, 104])

    signal = detect_price_breakout(db_session, TICKER)

    assert signal is not None
    assert signal["score"] == 0.6
    assert signal["detail"]["breakout_type"] == "gap_down"


def test_breakout_takes_precedence_over_gap(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 100, 115])

    assert breakout_type(db_session) == "breakout_up"


# --- Does not trigger ---


def test_close_inside_the_range_without_a_gap(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D, 106])

    assert detect_price_breakout(db_session, TICKER) is None


def test_no_rows(db_session: Session) -> None:
    assert detect_price_breakout(db_session, TICKER) is None


def test_only_the_latest_row_is_evaluated(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D, 150, 149])

    assert detect_price_breakout(db_session, TICKER) is None


# --- Exactly at the thresholds (all comparisons are strict) ---


def test_close_equal_to_the_20_day_high_is_not_a_breakout(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D, 110])

    assert detect_price_breakout(db_session, TICKER) is None


def test_close_equal_to_the_20_day_low_is_not_a_breakout(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 101, 100])

    assert detect_price_breakout(db_session, TICKER) is None


def test_gap_of_exactly_3_percent_is_not_a_gap(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 100, 103])

    assert detect_price_breakout(db_session, TICKER) is None


def test_gap_just_over_3_percent_is_a_gap(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 100, "103.01"])

    assert breakout_type(db_session) == "gap_up"


def test_drop_of_exactly_3_percent_is_not_a_gap(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 108, "104.76"])

    assert detect_price_breakout(db_session, TICKER) is None


def test_drop_just_over_3_percent_is_a_gap(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D[:-1], 108, "104.75"])

    assert breakout_type(db_session) == "gap_down"


# --- Not enough history and the 20-row and 30-day windows ---


def test_single_row_is_not_enough_history(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [100])

    assert detect_price_breakout(db_session, TICKER) is None


def test_two_rows_are_enough_for_a_20_day_breakout(db_session: Session, db_now: datetime) -> None:
    # NOTE: there is no minimum-history check, so a 1% rise after a single prior row counts as a
    # "20-day high" breakout (app/signals/detectors/price_breakout.py:21-25, 44).
    add_closes(db_session, TICKER, db_now, [100, 101])

    assert breakout_type(db_session) == "breakout_up"


def test_high_from_more_than_20_rows_back_is_ignored(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [200, *([100] * 20), 101])

    assert breakout_type(db_session) == "breakout_up"


def test_rows_older_than_30_days_are_ignored(db_session: Session, db_now: datetime) -> None:
    insert_rows(db_session, PriceOHLCV, price_rows(TICKER, db_now - timedelta(days=31), closes=[200]))
    add_closes(db_session, TICKER, db_now, [100, 101])

    assert breakout_type(db_session) == "breakout_up"


# --- Other tickers ---


def test_other_tickers_rows_are_ignored(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D, 111])
    add_closes(db_session, OTHER, db_now, [500] * 21)

    signal = detect_price_breakout(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["high_20d"] == 110.0
    assert detect_price_breakout(db_session, OTHER) is None


def test_other_ticker_breakout_does_not_trigger_this_ticker(db_session: Session, db_now: datetime) -> None:
    add_closes(db_session, TICKER, db_now, [*RANGE_20D, 106])
    add_closes(db_session, OTHER, db_now, [*RANGE_20D, 111])

    assert detect_price_breakout(db_session, TICKER) is None
    assert breakout_type(db_session, OTHER) == "breakout_up"


# --- Chunk boundaries (price_ohlcv is a hypertable with 7-day chunks) ---


def test_daily_history_across_several_chunks(db_session: Session, db_now: datetime) -> None:
    # Regression: the window aggregates once ran in the same SELECT as ORDER BY ... LIMIT 1, which on
    # a hypertable limited them to the newest chunk, so high_20d was NULL and this breakout was missed.
    add_closes(db_session, TICKER, db_now, [105] * 8 + [*RANGE_20D, 111])
    chunks = db_session.execute(
        text("SELECT count(DISTINCT tableoid) FROM price_ohlcv WHERE ticker = :t"), {"t": TICKER}
    ).scalar_one()
    assert chunks >= 4

    signal = detect_price_breakout(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["breakout_type"] == "breakout_up"
    assert signal["detail"]["high_20d"] == 110.0
    assert signal["detail"]["low_20d"] == 100.0
    assert signal["detail"]["prev_close"] == 107.0


def test_history_in_an_older_chunk_is_used(db_session: Session, chunk: tuple[datetime, datetime]) -> None:
    start, _ = chunk
    add_closes(db_session, TICKER, start - timedelta(hours=1), RANGE_20D)
    add_closes(db_session, TICKER, start + timedelta(minutes=1), [111])

    signal = detect_price_breakout(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["breakout_type"] == "breakout_up"
    assert signal["detail"]["high_20d"] == 110.0
    assert signal["detail"]["prev_close"] == 107.0


def test_peak_in_an_older_chunk_blocks_the_breakout(db_session: Session, chunk: tuple[datetime, datetime]) -> None:
    start, _ = chunk
    add_closes(db_session, TICKER, start - timedelta(hours=2), [200])
    insert_rows(
        db_session,
        PriceOHLCV,
        price_rows(TICKER, start + timedelta(minutes=2), closes=[100, 101], step=timedelta(minutes=1)),
    )

    assert detect_price_breakout(db_session, TICKER) is None

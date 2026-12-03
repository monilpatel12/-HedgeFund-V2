import statistics
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import PriceOHLCV
from app.signals.detectors.volume_spike import VOLUME_ZSCORE_THRESHOLD, detect_volume_spike
from tests.factories import insert_rows, price_rows

pytestmark = pytest.mark.db

TICKER = "AAA"
OTHER = "BBB"

# With the latest row included in its own 21-row baseline (as the SQL does), these six volumes give
# mean 920,000, sample stddev 40,000 and a z-score of exactly 2.0 for the last row.
AT_THRESHOLD = [900_000, 900_000, 900_000, 900_000, 920_000, 1_000_000]


def add_volumes(session: Session, ticker: str, end: datetime, volumes: list[int]) -> None:
    insert_rows(session, PriceOHLCV, price_rows(ticker, end, volumes=volumes))


def expected_z(volumes: list[int]) -> float:
    window = volumes[-21:]
    return (window[-1] - statistics.mean(window)) / statistics.stdev(window)


def test_default_threshold() -> None:
    assert VOLUME_ZSCORE_THRESHOLD == get_settings().volume_zscore_threshold == 2.0


def test_triggers_on_a_spike(db_session: Session, db_now: datetime) -> None:
    volumes = [1_000_000, 1_100_000] * 10 + [1_600_000]
    add_volumes(db_session, TICKER, db_now, volumes)

    signal = detect_volume_spike(db_session, TICKER)

    assert signal is not None
    z = expected_z(volumes)
    assert z >= 2.0
    assert signal["signal_type"] == "volume_spike"
    assert signal["ticker"] == TICKER
    assert signal["detail"]["z_score"] == pytest.approx(z)
    assert signal["score"] == pytest.approx(min(z / 3.0, 1.0))
    assert signal["detail"]["volume"] == 1_600_000
    assert signal["detail"]["threshold"] == VOLUME_ZSCORE_THRESHOLD


def test_score_is_capped_at_one(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, [1_000_000, 1_100_000] * 10 + [5_000_000])

    signal = detect_volume_spike(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["z_score"] > 3.0
    assert signal["score"] == 1.0


def test_does_not_trigger_on_normal_volume(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, [1_000_000, 1_100_000] * 10 + [1_100_000])

    assert detect_volume_spike(db_session, TICKER) is None


def test_z_score_exactly_at_threshold_triggers(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, AT_THRESHOLD)

    signal = detect_volume_spike(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["z_score"] == 2.0
    assert signal["score"] == pytest.approx(2.0 / 3.0)


def test_z_score_just_below_threshold_does_not_trigger(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, [*AT_THRESHOLD[:-1], 999_999])

    assert detect_volume_spike(db_session, TICKER) is None


def test_no_rows(db_session: Session) -> None:
    assert detect_volume_spike(db_session, TICKER) is None


def test_single_row_is_not_enough_history(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, [50_000_000])

    assert detect_volume_spike(db_session, TICKER) is None


def test_five_rows_can_never_reach_the_threshold(db_session: Session, db_now: datetime) -> None:
    # The latest row is part of its own baseline, so with n rows the largest possible z-score is
    # (n - 1) / sqrt(n): 1.79 for five rows. Six rows are the minimum that can fire.
    add_volumes(db_session, TICKER, db_now, [1_000_000] * 4 + [900_000_000])

    assert detect_volume_spike(db_session, TICKER) is None


def test_six_rows_are_enough_to_fire(db_session: Session, db_now: datetime) -> None:
    # NOTE: there is no minimum-history check; six days of data stand in for a 20-day baseline
    # (app/signals/detectors/volume_spike.py:22-31).
    add_volumes(db_session, TICKER, db_now, [1_000_000] * 5 + [900_000_000])

    assert detect_volume_spike(db_session, TICKER) is not None


def test_constant_volume_has_no_z_score(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, [1_000_000] * 21)

    assert detect_volume_spike(db_session, TICKER) is None


def test_only_the_latest_row_is_evaluated(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, [1_000_000, 1_100_000] * 10 + [9_000_000, 1_000_000])

    assert detect_volume_spike(db_session, TICKER) is None


def test_row_exactly_30_days_old_is_in_the_window(db_session: Session, db_now: datetime) -> None:
    timestamps = [db_now - timedelta(days=30), *(db_now - timedelta(days=d) for d in (4, 3, 2, 1)), db_now]
    rows = [
        {"timestamp": ts, "ticker": TICKER, "volume": volume, "source": "test"}
        for ts, volume in zip(timestamps, AT_THRESHOLD, strict=True)
    ]
    insert_rows(db_session, PriceOHLCV, rows)

    assert detect_volume_spike(db_session, TICKER) is not None


def test_row_older_than_30_days_is_outside_the_window(db_session: Session, db_now: datetime) -> None:
    timestamps = [
        db_now - timedelta(days=30, seconds=1),
        *(db_now - timedelta(days=d) for d in (4, 3, 2, 1)),
        db_now,
    ]
    rows = [
        {"timestamp": ts, "ticker": TICKER, "volume": volume, "source": "test"}
        for ts, volume in zip(timestamps, AT_THRESHOLD, strict=True)
    ]
    insert_rows(db_session, PriceOHLCV, rows)

    # Five rows remain in the window, which cannot reach z = 2.0.
    assert detect_volume_spike(db_session, TICKER) is None


def test_other_tickers_rows_are_ignored(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, AT_THRESHOLD)
    add_volumes(db_session, OTHER, db_now, [1, 2, 3, 4, 5, 999_999_999])

    signal = detect_volume_spike(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["z_score"] == 2.0


def test_other_ticker_spike_does_not_trigger_this_ticker(db_session: Session, db_now: datetime) -> None:
    add_volumes(db_session, TICKER, db_now, [1_000_000, 1_100_000] * 10 + [1_100_000])
    add_volumes(db_session, OTHER, db_now, [1_000_000, 1_100_000] * 10 + [9_000_000])

    assert detect_volume_spike(db_session, TICKER) is None
    assert detect_volume_spike(db_session, OTHER) is not None

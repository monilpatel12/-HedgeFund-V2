from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import PriceOHLCV
from app.signals.detectors import sector_momentum
from app.signals.detectors.sector_momentum import (
    SECTOR_MIN_COVERAGE,
    SECTOR_MOMENTUM_THRESHOLD,
    detect_sector_momentum,
)
from tests.factories import insert_rows, price_rows

pytestmark = pytest.mark.db

TICKER = "AAA"
PEERS = ["BBB", "CCC", "DDD", "EEE"]
OUTSIDER = "ZZZ"
WATCHLIST = [TICKER, *PEERS, OUTSIDER]


@pytest.fixture(autouse=True)
def sector_map(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    # The default SECTOR_MAP is empty, so the detector needs a map to do anything.
    mapping = {TICKER: "nuclear", **dict.fromkeys(PEERS, "nuclear"), OUTSIDER: "software"}
    monkeypatch.setattr(sector_momentum, "SECTOR_MAP", mapping)
    return mapping


def add_return(session: Session, ticker: str, now: datetime, start: float | str, end: float | str) -> None:
    """Six daily closes (rows 6..1 back from now), so the 5-row return is (end - start) / start."""
    insert_rows(session, PriceOHLCV, price_rows(ticker, now, closes=[start, start, start, start, start, end]))


def add_flat_peers(session: Session, now: datetime, peers: list[str] = PEERS) -> None:
    for peer in peers:
        add_return(session, peer, now, 100, 100)


def detect(session: Session, ticker: str = TICKER, watchlist: list[str] = WATCHLIST) -> dict | None:
    return detect_sector_momentum(session, ticker, watchlist)


def test_default_settings() -> None:
    settings = get_settings()
    assert SECTOR_MOMENTUM_THRESHOLD == settings.sector_momentum_threshold == 0.02
    assert SECTOR_MIN_COVERAGE == settings.sector_min_coverage == 0.6
    assert settings.sector_map == {}


def test_default_empty_sector_map_never_fires(
    db_session: Session, db_now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NOTE: SECTOR_MAP defaults to {} (app/core/config.py:76), so with default configuration this
    # detector returns None for every ticker.
    monkeypatch.setattr(sector_momentum, "SECTOR_MAP", {})
    add_return(db_session, TICKER, db_now, 100, 200)
    add_flat_peers(db_session, db_now)

    assert detect(db_session) is None


# --- Triggers ---


def test_outperforming_the_sector_median_triggers(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 104)
    add_flat_peers(db_session, db_now)

    signal = detect(db_session)

    assert signal is not None
    assert signal["signal_type"] == "sector_momentum"
    assert signal["ticker"] == TICKER
    assert signal["detail"]["ticker_return"] == pytest.approx(0.04)
    assert signal["detail"]["sector_median"] == 0.0
    assert signal["detail"]["sector"] == "nuclear"
    assert signal["detail"]["peers_with_data"] == 5
    assert signal["detail"]["total_peers"] == 5
    assert signal["score"] == pytest.approx(0.04 / 0.05)


def test_score_is_capped_at_one(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 120)
    add_flat_peers(db_session, db_now)

    signal = detect(db_session)

    assert signal is not None
    assert signal["score"] == 1.0


def test_median_includes_the_ticker_itself(db_session: Session, db_now: datetime) -> None:
    # NOTE: the ticker's own return is part of the "sector median" it is compared against
    # (app/signals/detectors/sector_momentum.py:81-82). With two names the median is the midpoint.
    add_return(db_session, TICKER, db_now, 100, 110)
    add_return(db_session, "BBB", db_now, 100, 100)

    signal = detect(db_session, watchlist=[TICKER, "BBB"])

    assert signal is not None
    assert signal["detail"]["sector_median"] == pytest.approx(0.05)


# --- Does not trigger, and exactly at the threshold ---


def test_in_line_with_the_sector_does_not_trigger(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 101)
    add_flat_peers(db_session, db_now)

    assert detect(db_session) is None


def test_outperformance_exactly_at_threshold_triggers(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 102)
    add_flat_peers(db_session, db_now)

    signal = detect(db_session)

    assert signal is not None
    assert signal["detail"]["ticker_return"] - signal["detail"]["sector_median"] == 0.02
    assert signal["score"] == pytest.approx(0.4)


def test_outperformance_just_below_threshold_does_not_trigger(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, "101.99")
    add_flat_peers(db_session, db_now)

    assert detect(db_session) is None


def test_ticker_without_a_sector(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, "NEW", db_now, 100, 200)

    assert detect(db_session, ticker="NEW", watchlist=[*WATCHLIST, "NEW"]) is None


# --- Not enough history and coverage ---


def test_ticker_with_fewer_than_six_rows(db_session: Session, db_now: datetime) -> None:
    insert_rows(db_session, PriceOHLCV, price_rows(TICKER, db_now, closes=[100, 100, 100, 100, 200]))
    add_flat_peers(db_session, db_now)

    assert detect(db_session) is None


def test_row_exactly_10_days_old_is_in_the_window(db_session: Session, db_now: datetime) -> None:
    rows = price_rows(TICKER, db_now, closes=[100, 100, 100, 100, 100, 200], step=timedelta(days=2))
    insert_rows(db_session, PriceOHLCV, rows)
    add_flat_peers(db_session, db_now)

    assert detect(db_session) is not None


def test_row_just_over_10_days_old_drops_the_return(db_session: Session, db_now: datetime) -> None:
    rows = price_rows(TICKER, db_now - timedelta(seconds=1), closes=[100, 100, 100, 100, 100], step=timedelta(days=2))
    rows[0]["timestamp"] = db_now - timedelta(days=10, seconds=1)
    insert_rows(db_session, PriceOHLCV, [*rows, *price_rows(TICKER, db_now, closes=[200])])
    add_flat_peers(db_session, db_now)

    assert detect(db_session) is None


def test_coverage_exactly_at_minimum_triggers(db_session: Session, db_now: datetime) -> None:
    # 5 names in the sector; 0.6 * 5 = 3 need data.
    add_return(db_session, TICKER, db_now, 100, 110)
    add_flat_peers(db_session, db_now, PEERS[:2])

    signal = detect(db_session)

    assert signal is not None
    assert signal["detail"]["peers_with_data"] == 3
    assert signal["detail"]["total_peers"] == 5


def test_coverage_below_minimum_does_not_trigger(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 110)
    add_flat_peers(db_session, db_now, PEERS[:1])

    assert detect(db_session) is None


def test_peers_outside_the_watchlist_are_ignored(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 110)
    add_flat_peers(db_session, db_now)

    signal = detect(db_session, watchlist=[TICKER, "BBB", "CCC"])

    assert signal is not None
    assert signal["detail"]["total_peers"] == 3


def test_ticker_missing_from_the_watchlist(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 110)
    add_flat_peers(db_session, db_now)

    assert detect(db_session, watchlist=PEERS) is None


# --- Other tickers ---


def test_other_sector_rows_do_not_affect_the_median(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 102)
    add_flat_peers(db_session, db_now)
    add_return(db_session, OUTSIDER, db_now, 100, 500)

    signal = detect(db_session)

    assert signal is not None
    assert signal["detail"]["sector_median"] == 0.0
    assert signal["detail"]["peers_with_data"] == 5


def test_peer_outperformance_does_not_trigger_this_ticker(db_session: Session, db_now: datetime) -> None:
    add_return(db_session, TICKER, db_now, 100, 100)
    add_flat_peers(db_session, db_now, PEERS[1:])
    add_return(db_session, PEERS[0], db_now, 100, 150)

    assert detect(db_session) is None
    assert detect(db_session, ticker=PEERS[0]) is not None

"""Daily price tasks take "today" from MARKET_TIMEZONE, not the machine's local date."""
from datetime import date
from typing import Any, Self

import pytest

from app.core.config import Settings
from app.tasks import backfill_history, ingest_price

MARKET_DAY = date(2026, 12, 4)


class FakeConnector:
    def __init__(self) -> None:
        self.ranges: list[tuple[str, date, date]] = []

    def fetch_ohlcv(self, ticker: str, *, from_date: date, to_date: date) -> list[Any]:
        self.ranges.append((ticker, from_date, to_date))
        return []


class FakeSession:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def merge(self, row: object) -> None:
        pass

    def add(self, row: object) -> None:
        pass

    def commit(self) -> None:
        pass


@pytest.fixture
def connector(monkeypatch: pytest.MonkeyPatch) -> FakeConnector:
    fake = FakeConnector()

    def market_today(_self: Settings, _now: object = None) -> date:
        return MARKET_DAY

    monkeypatch.setattr(Settings, "market_today", market_today)
    monkeypatch.setenv("WATCHLIST", "SMR")
    for module in (ingest_price, backfill_history):
        monkeypatch.setattr(module, "YFinanceConnector", lambda: fake)
        monkeypatch.setattr(module, "SyncSessionLocal", FakeSession)
    return fake


def test_ingest_price_ends_on_the_market_day(connector: FakeConnector) -> None:
    ingest_price.run(days_back=1)

    assert connector.ranges == [("SMR", date(2026, 12, 3), MARKET_DAY)]


def test_backfill_ends_on_the_market_day(connector: FakeConnector) -> None:
    backfill_history.run_backfill()

    assert connector.ranges == [("SMR", date(2026, 10, 5), MARKET_DAY)]

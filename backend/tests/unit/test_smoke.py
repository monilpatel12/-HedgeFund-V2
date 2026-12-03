import pytest

from app.core import config


def test_default_watchlist_has_20_tickers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WATCHLIST", raising=False)

    assert len(config.get_settings().watchlist) == 20

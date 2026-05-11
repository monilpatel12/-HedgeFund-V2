"""One-time historical data backfill for signal detector baseline.

Runs automatically on startup if the database has fewer than MIN_BARS_REQUIRED
price bars for any ticker in the watchlist. Fetches BACKFILL_DAYS of daily
OHLCV data via yfinance to give signal detectors an immediate baseline.
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

from sqlalchemy import func, select

from app.connectors.yfinance_connector import YFinanceConnector
from app.db.engine import SyncSessionLocal
from app.db.models import PriceOHLCV

logger = logging.getLogger(__name__)

# Configuration
MIN_BARS_REQUIRED = 30  # Minimum bars needed per ticker before backfill triggers
BACKFILL_DAYS = 60  # Days of history to fetch

_DEFAULT_WATCHLIST = "SMR,OKLO,LEU,NNE,VST,IONQ,RGTI,QUBT,PLTR,RKLB,SMCI,VRT,CRSP,FSLR,CCJ,LUNR,ANET,NBIS,HIMS,KULR"


def _parse_watchlist() -> list[str]:
    """Parse watchlist from environment variable."""
    raw = os.environ.get("WATCHLIST", _DEFAULT_WATCHLIST)
    return [t.strip() for t in raw.split(",") if t.strip()]


def check_needs_backfill() -> tuple[bool, dict[str, int]]:
    """Check if any ticker has fewer than MIN_BARS_REQUIRED price bars.
    
    Returns:
        Tuple of (needs_backfill: bool, bar_counts: dict mapping ticker to count)
    """
    watchlist = _parse_watchlist()
    bar_counts: dict[str, int] = {}
    
    with SyncSessionLocal() as session:
        for ticker in watchlist:
            stmt = select(func.count()).select_from(PriceOHLCV).where(
                PriceOHLCV.ticker == ticker
            )
            count = session.execute(stmt).scalar() or 0
            bar_counts[ticker] = count
    
    needs_backfill = any(count < MIN_BARS_REQUIRED for count in bar_counts.values())
    return needs_backfill, bar_counts


def run_backfill() -> dict:
    """Fetch historical OHLCV data for all watchlist tickers.
    
    Returns:
        Summary dict with tickers processed, rows inserted, and errors.
    """
    watchlist = _parse_watchlist()
    connector = YFinanceConnector()
    
    today = date.today()
    from_date = today - timedelta(days=BACKFILL_DAYS)
    
    total_rows = 0
    errors: list[str] = []
    ticker_stats: dict[str, int] = {}
    
    logger.info(
        "[BACKFILL] Starting historical data backfill: %d tickers, %d days back",
        len(watchlist), BACKFILL_DAYS
    )
    
    for ticker in watchlist:
        try:
            snapshots = connector.fetch_ohlcv(ticker, from_date=from_date, to_date=today)
            
            with SyncSessionLocal() as session:
                inserted = 0
                for snap in snapshots:
                    row = PriceOHLCV(
                        timestamp=snap.timestamp,
                        ticker=snap.ticker,
                        open=snap.open,
                        high=snap.high,
                        low=snap.low,
                        close=snap.close,
                        volume=snap.volume,
                        source="yfinance_backfill",
                    )
                    session.merge(row)
                    inserted += 1
                session.commit()
            
            ticker_stats[ticker] = inserted
            total_rows += inserted
            logger.info("[BACKFILL] %s — inserted %d bars", ticker, inserted)
            
        except Exception as exc:
            msg = f"{ticker}: {exc}"
            logger.error("[BACKFILL] Error fetching %s: %s", ticker, exc)
            errors.append(msg)
    
    result = {
        "tickers": len(watchlist),
        "rows_inserted": total_rows,
        "ticker_stats": ticker_stats,
        "errors": errors,
    }
    
    logger.info(
        "[BACKFILL] Complete — %d tickers, %d total rows, %d errors",
        len(watchlist), total_rows, len(errors)
    )
    
    return result


def backfill_if_needed() -> dict | None:
    """Check if backfill is needed and run it if so.
    
    Returns:
        Backfill result dict if backfill was run, None if not needed.
    """
    needs_backfill, bar_counts = check_needs_backfill()
    
    if not needs_backfill:
        logger.info(
            "[BACKFILL] Not needed — all tickers have >= %d bars. Min count: %d",
            MIN_BARS_REQUIRED,
            min(bar_counts.values()) if bar_counts else 0
        )
        return None
    
    # Log which tickers need data
    tickers_needing_data = [
        f"{t}({c})" for t, c in bar_counts.items() if c < MIN_BARS_REQUIRED
    ]
    logger.info(
        "[BACKFILL] Required — %d tickers have < %d bars: %s",
        len(tickers_needing_data),
        MIN_BARS_REQUIRED,
        ", ".join(tickers_needing_data[:10]) + ("..." if len(tickers_needing_data) > 10 else "")
    )
    
    return run_backfill()

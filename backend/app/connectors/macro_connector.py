"""MacroConnector — fetches market-wide macro indicators via yfinance.

Provides VIX, treasury yields, yield curve spread, S&P 500 daily change,
USD index (DXY), and crude oil prices. Results are cached in Redis to avoid
rate limiting and ensure all agent calls read from the same snapshot.

Designed for the Soros and Druckenmiller personas who need macro context
to assess regime stability, fear levels, and chaos conditions.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import yfinance as yf

logger = logging.getLogger(__name__)

# Redis key for cached macro indicators
MACRO_CACHE_KEY = "macro:indicators"
MACRO_CACHE_TTL = 1800  # 30 minutes — double the fetch interval for safety


def _safe_fetch_latest_close(ticker_symbol: str) -> Optional[float]:
    """Fetch the latest closing price for a ticker, returning None on failure."""
    try:
        ticker = yf.Ticker(ticker_symbol)
        hist = ticker.history(period="2d")  # 2 days to handle weekends/holidays
        if hist.empty:
            logger.warning("No data returned for %s", ticker_symbol)
            return None
        return float(hist["Close"].iloc[-1])
    except Exception as exc:
        logger.error("Failed to fetch %s: %s", ticker_symbol, exc)
        return None


def _safe_fetch_daily_change(ticker_symbol: str) -> Optional[float]:
    """Fetch the daily percentage change for a ticker."""
    try:
        ticker = yf.Ticker(ticker_symbol)
        hist = ticker.history(period="5d")  # 5 days to ensure we have 2 trading days
        if len(hist) < 2:
            logger.warning("Insufficient history for %s daily change", ticker_symbol)
            return None
        prev_close = float(hist["Close"].iloc[-2])
        curr_close = float(hist["Close"].iloc[-1])
        if prev_close == 0:
            return None
        return round(((curr_close - prev_close) / prev_close) * 100, 2)
    except Exception as exc:
        logger.error("Failed to fetch daily change for %s: %s", ticker_symbol, exc)
        return None


def classify_fear_level(vix: Optional[float]) -> str:
    """Classify market fear level based on VIX value.
    
    - Below 20: low (complacency)
    - 20-30: elevated (caution)
    - 30-40: high (fear)
    - Above 40: extreme (panic)
    """
    if vix is None:
        return "unknown"
    if vix < 20:
        return "low"
    elif vix < 30:
        return "elevated"
    elif vix < 40:
        return "high"
    else:
        return "extreme"


def classify_yield_curve(spread: Optional[float]) -> str:
    """Classify yield curve state based on 10Y-2Y spread.
    
    - Negative spread: inverted (recession warning)
    - 0-0.5: flat (slowing growth)
    - 0.5-1.5: normal
    - Above 1.5: steep (expansion)
    """
    if spread is None:
        return "unknown"
    if spread < 0:
        return "inverted"
    elif spread < 0.5:
        return "flat"
    elif spread < 1.5:
        return "normal"
    else:
        return "steep"


class MacroConnector:
    """Fetches and caches market-wide macro indicators.
    
    All data comes from yfinance (free, no API key required).
    Results are cached in Redis to avoid rate limiting.
    """

    # Ticker symbols for macro indicators
    TICKERS = {
        "vix": "^VIX",           # CBOE Volatility Index
        "treasury_10y": "^TNX",  # 10-Year Treasury Yield
        "treasury_2y": "^IRX",   # 13-Week Treasury Bill (proxy for short-term)
        "sp500": "^GSPC",        # S&P 500 Index
        "dxy": "DX-Y.NYB",       # US Dollar Index
        "crude_oil": "CL=F",     # Crude Oil Futures
    }

    def __init__(self, redis_client: Any) -> None:
        """Initialize with a Redis client for caching."""
        self._redis = redis_client

    def fetch_all(self) -> dict[str, Any]:
        """Fetch all macro indicators from yfinance.
        
        Returns a dict with all indicators. On partial failure, returns
        whatever data was successfully fetched.
        """
        logger.info("Fetching macro indicators from yfinance...")
        
        # Fetch individual indicators
        vix = _safe_fetch_latest_close(self.TICKERS["vix"])
        treasury_10y = _safe_fetch_latest_close(self.TICKERS["treasury_10y"])
        treasury_2y = _safe_fetch_latest_close(self.TICKERS["treasury_2y"])
        sp500_change = _safe_fetch_daily_change(self.TICKERS["sp500"])
        dxy = _safe_fetch_latest_close(self.TICKERS["dxy"])
        crude_oil = _safe_fetch_latest_close(self.TICKERS["crude_oil"])

        # Calculate derived indicators
        yield_curve_spread = None
        if treasury_10y is not None and treasury_2y is not None:
            yield_curve_spread = round(treasury_10y - treasury_2y, 2)

        # Build the result
        result = {
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "vix": vix,
            "fear_level": classify_fear_level(vix),
            "treasury_10y_yield": treasury_10y,
            "treasury_2y_yield": treasury_2y,
            "yield_curve_spread": yield_curve_spread,
            "yield_curve_state": classify_yield_curve(yield_curve_spread),
            "sp500_daily_change_pct": sp500_change,
            "usd_index_dxy": dxy,
            "crude_oil_price": crude_oil,
        }

        # Log summary
        logger.info(
            "Macro indicators fetched: VIX=%.1f (%s), yield_spread=%.2f (%s), "
            "SP500=%+.2f%%, DXY=%.2f, crude=$%.2f",
            vix or 0,
            result["fear_level"],
            yield_curve_spread or 0,
            result["yield_curve_state"],
            sp500_change or 0,
            dxy or 0,
            crude_oil or 0,
        )

        return result

    def fetch_and_cache(self) -> dict[str, Any]:
        """Fetch macro indicators and cache in Redis.
        
        On fetch failure for any indicator, merges with cached values
        to provide the best available data.
        """
        # Try to get existing cache first (for fallback)
        cached = self.get_cached()

        # Fetch fresh data
        fresh = self.fetch_all()

        # Merge: use fresh values where available, fall back to cached
        if cached:
            for key, value in fresh.items():
                if value is None and key in cached:
                    fresh[key] = cached[key]
                    logger.info("Using cached value for %s", key)

        # Store in Redis
        try:
            self._redis.setex(
                MACRO_CACHE_KEY,
                MACRO_CACHE_TTL,
                json.dumps(fresh),
            )
            logger.info("Macro indicators cached in Redis (TTL=%ds)", MACRO_CACHE_TTL)
        except Exception as exc:
            logger.error("Failed to cache macro indicators: %s", exc)

        return fresh

    def get_cached(self) -> Optional[dict[str, Any]]:
        """Retrieve cached macro indicators from Redis.
        
        Returns None if no cache exists or on Redis error.
        """
        try:
            raw = self._redis.get(MACRO_CACHE_KEY)
            if raw is None:
                return None
            return json.loads(raw)
        except Exception as exc:
            logger.error("Failed to read macro cache: %s", exc)
            return None

    def get_indicators(self) -> dict[str, Any]:
        """Get macro indicators, preferring cache, fetching if needed.
        
        This is the primary method agents should use. It:
        1. Tries to read from Redis cache
        2. If cache miss, fetches and caches
        3. If fetch fails, returns whatever cached data exists
        """
        cached = self.get_cached()
        if cached is not None:
            logger.debug("Returning cached macro indicators (fetched_at=%s)", cached.get("fetched_at"))
            return cached

        logger.info("Cache miss — fetching macro indicators")
        return self.fetch_and_cache()

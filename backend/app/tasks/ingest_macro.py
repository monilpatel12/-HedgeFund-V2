"""Celery task for scheduled macro indicator ingestion.

Fetches VIX, treasury yields, yield curve spread, S&P 500 daily change,
USD index, and crude oil prices every 15 minutes. Results are cached in
Redis for agent consumption.

This task is registered in celery_app.py's beat_schedule.
"""

from __future__ import annotations

import logging

import redis

from app.connectors.macro_connector import MacroConnector
from app.core.config import get_settings
from app.tasks.celery_app import app

logger = logging.getLogger(__name__)

_REDIS_URL = get_settings().redis_url.get_secret_value()


@app.task(name="app.tasks.ingest_macro.run", bind=True, max_retries=2)
def run(self) -> dict:
    """Fetch and cache macro indicators.
    
    Returns a summary dict with fetch status and key values.
    """
    r = redis.from_url(_REDIS_URL)
    
    try:
        connector = MacroConnector(r)
        indicators = connector.fetch_and_cache()
        
        logger.info(
            "ingest_macro complete — VIX=%.1f (%s), yield_spread=%.2f, SP500=%+.2f%%",
            indicators.get("vix") or 0,
            indicators.get("fear_level", "unknown"),
            indicators.get("yield_curve_spread") or 0,
            indicators.get("sp500_daily_change_pct") or 0,
        )
        
        return {
            "status": "success",
            "fetched_at": indicators.get("fetched_at"),
            "vix": indicators.get("vix"),
            "fear_level": indicators.get("fear_level"),
            "yield_curve_spread": indicators.get("yield_curve_spread"),
            "yield_curve_state": indicators.get("yield_curve_state"),
            "sp500_daily_change_pct": indicators.get("sp500_daily_change_pct"),
        }
        
    except Exception as exc:
        logger.exception("ingest_macro failed: %s", exc)
        raise self.retry(exc=exc, countdown=60)
        
    finally:
        r.close()

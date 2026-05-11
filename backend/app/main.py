from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.routers.pipeline import router as pipeline_router
from app.routers.events import router as events_router
from app.routers.opportunities import router as opportunities_router
from app.routers.signals import router as signals_router
from app.tasks.analyse_opportunity import PERSONA_MODEL_MAP

logger = logging.getLogger(__name__)


def _check_api_keys() -> None:
    """Check for required API keys at startup and log errors if missing."""
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY")
    openrouter_key = os.environ.get("OPENROUTER_API_KEY")
    
    if not deepseek_key:
        logger.error("[STARTUP ERROR] DEEPSEEK_API_KEY not set")
    else:
        logger.info("[STARTUP] DEEPSEEK_API_KEY is configured")
    
    if not openrouter_key:
        logger.error("[STARTUP ERROR] OPENROUTER_API_KEY not set")
    else:
        logger.info("[STARTUP] OPENROUTER_API_KEY is configured")


def _log_routing_table() -> None:
    """Log the persona-to-model routing table at startup."""
    logger.info("[STARTUP] Agent routing table loaded: %s", PERSONA_MODEL_MAP)


def _run_historical_backfill() -> None:
    """Run historical data backfill if database lacks sufficient price bars."""
    try:
        from app.tasks.backfill_history import backfill_if_needed
        result = backfill_if_needed()
        if result:
            logger.info(
                "[STARTUP] Historical backfill complete: %d rows inserted",
                result.get("rows_inserted", 0)
            )
    except Exception as exc:
        logger.error("[STARTUP ERROR] Historical backfill failed: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    _check_api_keys()
    _log_routing_table()
    _run_historical_backfill()
    yield
    # Shutdown


app = FastAPI(
    title="HedgeFund V2 API",
    lifespan=lifespan,
)


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "hedgefund-api"}


app.include_router(signals_router)
app.include_router(events_router)
app.include_router(opportunities_router)
app.include_router(pipeline_router)

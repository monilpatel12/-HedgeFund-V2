from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.routers.pipeline import router as pipeline_router
from app.routers.events import router as events_router
from app.routers.llm import router as llm_router
from app.routers.opportunities import router as opportunities_router
from app.routers.signals import router as signals_router
from app.tasks.analyse_opportunity import PERSONA_MODEL_MAP

logger = logging.getLogger(__name__)


def _check_api_keys() -> None:
    """Check the API keys for providers the personas actually route to.

    Only providers referenced by PERSONA_MODEL_MAP are checked, so an unused
    provider's key being absent is not reported as a startup error.
    """
    from app.llm.wrapper import PROVIDER_CONFIG

    for provider in sorted({provider for provider, _ in PERSONA_MODEL_MAP.values()}):
        config = PROVIDER_CONFIG.get(provider)
        if config is None:
            logger.error("[STARTUP ERROR] Unknown provider '%s' in routing table", provider)
            continue

        env_var = config["api_key_env"]
        if get_settings().api_key_for(provider):
            logger.info("[STARTUP] %s is configured", env_var)
        else:
            logger.error(
                "[STARTUP ERROR] %s not set — every persona routed to '%s' will fail",
                env_var,
                provider,
            )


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
    configure_logging()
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
app.include_router(llm_router)

"""Periodic LLM model catalog health check (Celery beat, every 6 hours)."""
from __future__ import annotations

import asyncio
from typing import Any

from app.core.redis_client import async_client
from app.llm.health import run_health_check
from app.tasks.celery_app import app


async def _run() -> dict[str, Any]:
    redis_client = async_client()
    try:
        return await run_health_check(redis_client)
    finally:
        await redis_client.aclose()


@app.task(name="app.tasks.llm_health_check.run")
def run() -> dict[str, Any]:
    """Check configured chain models against provider /models endpoints."""
    return asyncio.run(_run())

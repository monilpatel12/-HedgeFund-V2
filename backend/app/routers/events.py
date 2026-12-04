"""FastAPI SSE endpoint for real-time pipeline event streaming (Plan 03-04).

Subscribes to the ``pipeline:events`` Redis Pub/Sub channel via
``redis.asyncio`` and streams every published event to connected clients
as Server-Sent Events.  Phase 4 frontend consumes this stream to update
the opportunity dashboard in real time.

Events published by Celery workers (publisher.py):
  AGENT_STARTED, AGENT_COMPLETE, COMMITTEE_COMPLETE, DECISION_MADE.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter
from sse_starlette.sse import EventSourceResponse

from app.core.redis_client import async_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/events", tags=["events"])

EVENTS_CHANNEL = "pipeline:events"
# Longest wait for one pub/sub message before polling again. The client's read
# timeout is set above it (async_client(max_block_seconds=...)), so a quiet
# channel is never mistaken for a dead connection.
SSE_POLL_SECONDS = 15.0


@router.get("/stream")
async def stream_pipeline_events() -> EventSourceResponse:
    """Stream pipeline events from Redis Pub/Sub as Server-Sent Events.

    Each SSE message has ``event: pipeline`` and ``data`` containing the
    JSON-serialised event payload published by a Celery worker.

    The client is responsible for reconnect logic (EventSource API handles
    this automatically in browsers).
    """

    async def event_generator():
        r = async_client(max_block_seconds=SSE_POLL_SECONDS)
        pubsub = r.pubsub()
        await pubsub.subscribe(EVENTS_CHANNEL)
        logger.info("SSE client subscribed to %s", EVENTS_CHANNEL)
        try:
            while True:
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=SSE_POLL_SECONDS)
                if message is None or message["type"] != "message":
                    continue
                data = message["data"]
                if isinstance(data, bytes):
                    data = data.decode("utf-8")
                yield {"event": "pipeline", "data": data}
        finally:
            await pubsub.unsubscribe(EVENTS_CHANNEL)
            await pubsub.aclose()
            await r.aclose()
            logger.info("SSE client disconnected from %s", EVENTS_CHANNEL)

    return EventSourceResponse(event_generator())

"""Redis client factory with explicit timeouts.

redis-py's connection defaults change between releases (8.x defaults
socket_timeout to 5 s), so clients are built here with every timeout stated.

This module must not import from the rest of the app package except app.core.config.
"""
from __future__ import annotations

import redis
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.retry import Retry

from app.core.config import get_settings

CONNECT_TIMEOUT_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 5
HEALTH_CHECK_INTERVAL_SECONDS = 30
# Margin between the longest server-side block (e.g. BLPOP timeout) and the socket read timeout.
BLOCKING_READ_MARGIN_SECONDS = 10


def sync_client(*, max_block_seconds: float | None = None) -> redis.Redis:
    """Build a synchronous Redis client from REDIS_URL.

    Args:
        max_block_seconds: The longest server-side block this client issues
            (for example a BLPOP timeout). The socket read timeout is set above
            it so an empty-queue wait is never mistaken for a dead connection.
            Leave as None for clients that only run non-blocking commands.
    """
    socket_timeout = (
        COMMAND_TIMEOUT_SECONDS
        if max_block_seconds is None
        else max_block_seconds + BLOCKING_READ_MARGIN_SECONDS
    )
    return redis.Redis.from_url(
        get_settings().redis_url.get_secret_value(),
        socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
        socket_timeout=socket_timeout,
        health_check_interval=HEALTH_CHECK_INTERVAL_SECONDS,
        retry=Retry(ExponentialBackoff(cap=10, base=1), 3),
        retry_on_error=[RedisConnectionError, RedisTimeoutError],
    )

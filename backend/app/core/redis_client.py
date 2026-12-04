"""Redis client factory with explicit timeouts.

redis-py's connection defaults change between releases (8.x defaults
socket_timeout to 5 s), so clients are built here with every timeout stated.
This is the only module that builds Redis clients from REDIS_URL: everything
else calls sync_client() or async_client().

This module must not import from the rest of the app package except app.core.config.
"""
from __future__ import annotations

import redis
import redis.asyncio as aioredis
from redis.asyncio.retry import Retry as AsyncRetry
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
    return redis.Redis.from_url(
        get_settings().redis_url.get_secret_value(),
        socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
        socket_timeout=_socket_timeout(max_block_seconds),
        health_check_interval=HEALTH_CHECK_INTERVAL_SECONDS,
        retry=Retry(ExponentialBackoff(cap=10, base=1), 3),
        retry_on_error=[RedisConnectionError, RedisTimeoutError],
    )


def async_client(*, max_block_seconds: float | None = None) -> aioredis.Redis:
    """Build an asyncio Redis client from REDIS_URL, with the same timeouts and retries as sync_client.

    Args:
        max_block_seconds: As for sync_client: the longest wait this client makes for the
            server (a BLPOP timeout, or the poll timeout of a pub/sub get_message loop).
            The caller closes the client with ``await client.aclose()``.
    """
    return aioredis.Redis.from_url(
        get_settings().redis_url.get_secret_value(),
        socket_connect_timeout=CONNECT_TIMEOUT_SECONDS,
        socket_timeout=_socket_timeout(max_block_seconds),
        health_check_interval=HEALTH_CHECK_INTERVAL_SECONDS,
        retry=AsyncRetry(ExponentialBackoff(cap=10, base=1), 3),
        retry_on_error=[RedisConnectionError, RedisTimeoutError],
    )


def _socket_timeout(max_block_seconds: float | None) -> float:
    if max_block_seconds is None:
        return COMMAND_TIMEOUT_SECONDS
    return max_block_seconds + BLOCKING_READ_MARGIN_SECONDS

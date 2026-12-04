from typing import Any

import pytest
import redis
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.core import redis_client
from app.core.redis_client import async_client, sync_client


def _kwargs(client: redis.Redis) -> dict[str, Any]:
    return client.connection_pool.connection_kwargs


def test_timeouts_are_explicit() -> None:
    kwargs = _kwargs(sync_client())

    assert kwargs["socket_connect_timeout"] == 5
    assert kwargs["socket_timeout"] == 5
    assert kwargs["health_check_interval"] == 30


def test_timeouts_come_from_the_module_constants() -> None:
    kwargs = _kwargs(sync_client())

    assert kwargs["socket_connect_timeout"] == redis_client.CONNECT_TIMEOUT_SECONDS
    assert kwargs["socket_timeout"] == redis_client.COMMAND_TIMEOUT_SECONDS
    assert kwargs["health_check_interval"] == redis_client.HEALTH_CHECK_INTERVAL_SECONDS


@pytest.mark.parametrize(("max_block", "expected"), [(0, 10), (5, 15), (30, 40), (2.5, 12.5)])
def test_blocking_clients_read_past_the_longest_block(max_block: float, expected: float) -> None:
    kwargs = _kwargs(sync_client(max_block_seconds=max_block))

    assert kwargs["socket_timeout"] == expected
    assert kwargs["socket_connect_timeout"] == 5


def test_retry_policy() -> None:
    kwargs = _kwargs(sync_client())
    retry = kwargs["retry"]

    assert retry.get_retries() == 3
    assert retry._backoff == ExponentialBackoff(cap=10, base=1)
    assert kwargs["retry_on_error"] == [RedisConnectionError, RedisTimeoutError]


def test_default_url_is_the_compose_service() -> None:
    kwargs = _kwargs(sync_client())

    assert (kwargs["host"], kwargs["port"], kwargs["db"]) == ("redis", 6379, 0)


def test_url_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://cache.internal:6380/3")

    kwargs = _kwargs(sync_client())

    assert (kwargs["host"], kwargs["port"], kwargs["db"]) == ("cache.internal", 6380, 3)


def test_each_call_builds_a_new_client() -> None:
    assert sync_client() is not sync_client()


# --- async_client ---


async def test_async_client_has_the_same_timeouts_and_retries() -> None:
    client = async_client()
    try:
        kwargs = client.connection_pool.connection_kwargs
        assert kwargs["socket_connect_timeout"] == redis_client.CONNECT_TIMEOUT_SECONDS
        assert kwargs["socket_timeout"] == redis_client.COMMAND_TIMEOUT_SECONDS
        assert kwargs["health_check_interval"] == redis_client.HEALTH_CHECK_INTERVAL_SECONDS
        assert kwargs["retry"].get_retries() == 3
        assert kwargs["retry_on_error"] == [RedisConnectionError, RedisTimeoutError]
        assert (kwargs["host"], kwargs["port"], kwargs["db"]) == ("redis", 6379, 0)
    finally:
        await client.aclose()


async def test_async_blocking_client_reads_past_its_longest_block() -> None:
    client = async_client(max_block_seconds=15)
    try:
        assert client.connection_pool.connection_kwargs["socket_timeout"] == 25
    finally:
        await client.aclose()


def test_sse_poll_wait_is_shorter_than_its_read_timeout() -> None:
    from app.routers import events

    assert events.SSE_POLL_SECONDS < events.SSE_POLL_SECONDS + redis_client.BLOCKING_READ_MARGIN_SECONDS
    assert redis_client._socket_timeout(events.SSE_POLL_SECONDS) > events.SSE_POLL_SECONDS

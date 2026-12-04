import logging
import re
from collections.abc import Iterator

import pytest
from celery.signals import setup_logging

from app.core import logging as app_logging
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.tasks import celery_app

LINE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4} (?P<level>[A-Z]+) (?P<name>\S+) (?P<message>.*)$")


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    adopted = {name: (list(logging.getLogger(name).handlers), logging.getLogger(name).propagate)
               for name in app_logging._ADOPTED_LOGGERS}
    yield
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    for name, (handlers, propagate) in adopted.items():
        logging.getLogger(name).handlers[:] = handlers
        logging.getLogger(name).propagate = propagate


def _our_handlers() -> list[logging.Handler]:
    return [h for h in logging.getLogger().handlers if getattr(h, "_hedgefund_handler", False)]


def _format(message: str, *args: object, exc_info: bool = False, name: str = "app.test") -> str:
    record = logging.getLogger(name).makeRecord(name, logging.INFO, __file__, 1, message, args, None)
    if exc_info:
        try:
            _fail()
        except RuntimeError:
            import sys

            record.exc_info = sys.exc_info()
    return _our_handlers()[0].format(record)


def _fail() -> None:
    raise RuntimeError("boom\nsecond line")


def test_one_line_with_time_level_name_and_message() -> None:
    configure_logging()

    match = LINE.match(_format("scan %s done in %d s", "SMR", 3))

    assert match is not None
    assert match.group("level", "name", "message") == ("INFO", "app.test", "scan SMR done in 3 s")


def test_tracebacks_stay_on_one_line() -> None:
    configure_logging()

    text = _format("failed", exc_info=True)

    assert "\n" not in text
    assert r"RuntimeError: boom\nsecond line" in text


def test_level_comes_from_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "warning")
    get_settings.cache_clear()

    configure_logging()

    assert get_settings().log_level == "WARNING"
    assert logging.getLogger().level == logging.WARNING


def test_default_level_is_info() -> None:
    configure_logging()

    assert logging.getLogger().level == logging.INFO


def test_calling_twice_keeps_one_handler() -> None:
    configure_logging()
    configure_logging()

    assert len(_our_handlers()) == 1


def test_uvicorn_loggers_go_through_the_root_handler() -> None:
    logging.getLogger("uvicorn.access").addHandler(logging.NullHandler())
    logging.getLogger("uvicorn.access").propagate = False

    configure_logging()

    assert logging.getLogger("uvicorn.access").handlers == []
    assert logging.getLogger("uvicorn.access").propagate is True


def test_secrets_are_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-secret-789")
    monkeypatch.setenv("REDIS_URL", "redis://:redis-pass-123@redis:6379/0")
    get_settings.cache_clear()
    configure_logging()

    text = _format("key=%s url=%s pw=%s", "nvapi-secret-789", "redis://:redis-pass-123@redis:6379/0", "redis-pass-123")

    assert "nvapi-secret-789" not in text
    assert "redis-pass-123" not in text
    assert text.endswith("key=*** url=*** pw=***")


def test_a_redis_url_without_a_password_is_not_masked() -> None:
    configure_logging()

    assert _format("connecting to %s", "redis://redis:6379/0").endswith("connecting to redis://redis:6379/0")


def test_celery_worker_and_beat_use_this_setup() -> None:
    receivers = [ref() for _, ref in setup_logging.receivers]

    assert celery_app._configure_celery_logging in receivers


def test_invalid_log_level_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="log_level"):
        get_settings()

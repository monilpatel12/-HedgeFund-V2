"""One logging setup for the API, the Celery worker and Celery beat.

configure_logging() puts a single stream handler on the root logger. Each record
is written as one line: time, level, logger name, message. A traceback is kept
on the same line (newlines become a literal "\\n"). The level comes from LOG_LEVEL.

Configured secrets (API keys, database and Redis URLs and their passwords) are
masked in the final text, as a last line of defence. Code must still never log
secrets, prompts or response bodies in the first place.

This module must not import from the rest of the app package except app.core.config.
"""
from __future__ import annotations

import logging
from urllib.parse import urlsplit

from app.core.config import Settings, get_settings

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
MASK = "***"
# Shorter values are not masked: they would hide ordinary words and numbers.
MIN_SECRET_LENGTH = 6
# Loggers that ship their own handlers; they are routed through the root handler instead.
_ADOPTED_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "celery")


class OneLineFormatter(logging.Formatter):
    """Formats a record on one line and masks known secret values."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__(LOG_FORMAT, DATE_FORMAT)
        # Longest first, so a URL is masked whole before its password is.
        self._secrets = sorted(set(secrets), key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, MASK)
        return text.replace("\r\n", "\\n").replace("\n", "\\n")


def secret_values(settings: Settings) -> list[str]:
    """Every configured secret worth masking, including passwords inside connection URLs."""
    candidates = [
        settings.database_url,
        settings.postgres_password,
        settings.redis_url,
        settings.deepseek_api_key,
        settings.openrouter_api_key,
        settings.nvidia_api_key,
        settings.gemini_api_key,
        settings.massive_api_key,
        settings.fmp_api_key,
    ]
    values: list[str] = []
    for secret in candidates:
        if secret is None:
            continue
        value = secret.get_secret_value().strip()
        if "://" not in value:
            values.append(value)
            continue
        # A connection URL is masked only when it carries a password (redis://redis:6379/0 is not secret).
        try:
            password = urlsplit(value).password
        except ValueError:
            password = None
        if password:
            values.extend([value, password])
    return [v for v in values if len(v) >= MIN_SECRET_LENGTH]


def configure_logging(level: str | None = None) -> None:
    """Install the root handler. Safe to call more than once: the previous handler is replaced."""
    settings = get_settings()
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_hedgefund_handler", False):
            root.removeHandler(handler)

    handler = logging.StreamHandler()
    handler.setFormatter(OneLineFormatter(secret_values(settings)))
    handler._hedgefund_handler = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(level or settings.log_level)

    for name in _ADOPTED_LOGGERS:
        adopted = logging.getLogger(name)
        adopted.handlers.clear()
        adopted.propagate = True

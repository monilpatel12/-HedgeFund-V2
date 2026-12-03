import importlib
import os
from collections.abc import Callable, Iterator
from types import ModuleType
from unittest import mock

import pytest

from app.core.config import Settings, get_settings

DUMMY_DATABASE_URL = "postgresql+asyncpg://test:test@localhost:5432/hedgefund_test_unused"

# Some app modules read settings into constants at import time, which happens during test
# collection, before any fixture runs. Start every test session from the documented defaults,
# not from the developer's shell or a container's .env.
for _name, _field in Settings.model_fields.items():
    _alias = _field.validation_alias
    os.environ.pop(_alias if isinstance(_alias, str) else _name.upper(), None)
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or DUMMY_DATABASE_URL


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point DATABASE_URL at the test database (or a dummy) and give each test fresh settings."""
    monkeypatch.setenv("DATABASE_URL", os.environ.get("TEST_DATABASE_URL") or DUMMY_DATABASE_URL)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def reload_with_env() -> Iterator[Callable[..., ModuleType]]:
    """Re-import a module with extra environment variables, then restore it to defaults afterwards."""
    reloaded: list[ModuleType] = []

    def _reload(module: ModuleType, **env: str) -> ModuleType:
        with mock.patch.dict(os.environ, env):
            get_settings.cache_clear()
            fresh = importlib.reload(module)
        get_settings.cache_clear()
        reloaded.append(fresh)
        return fresh

    yield _reload

    get_settings.cache_clear()
    for module in reloaded:
        importlib.reload(module)

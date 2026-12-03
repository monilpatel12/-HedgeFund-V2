"""Fixtures for tests that need a real Postgres/Timescale database.

Set TEST_DATABASE_URL (database name must be hedgefund_test) to run them; otherwise they are skipped.
"""

import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from app.db.models import Base

TEST_DATABASE_NAME = "hedgefund_test"
BACKEND_DIR = Path(__file__).resolve().parents[2]


def _sync_url() -> URL | None:
    raw = os.environ.get("TEST_DATABASE_URL")
    if not raw:
        return None
    url = make_url(raw)
    # The app uses asyncpg; detectors and Alembic run on psycopg2 (same rule as app/db/engine.py).
    return url.set(drivername="postgresql+psycopg2")


def _create_database_if_missing(url: URL) -> None:
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": TEST_DATABASE_NAME}
            ).scalar()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{TEST_DATABASE_NAME}"'))
    finally:
        admin.dispose()


def _run_migrations() -> None:
    # No config file: alembic/env.py would otherwise call logging.config.fileConfig and
    # disable the app's loggers for the rest of the test session.
    config = Config()
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(config, "head")


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    url = _sync_url()
    if url is None:
        pytest.skip("TEST_DATABASE_URL is not set")
    if url.database != TEST_DATABASE_NAME:
        pytest.fail(
            f"TEST_DATABASE_URL must point at a database named {TEST_DATABASE_NAME!r} "
            f"(got {url.database!r}); db tests truncate every table."
        )

    _create_database_if_missing(url)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))
    _run_migrations()

    yield engine
    engine.dispose()


@pytest.fixture
def db_session(db_engine: Engine) -> Iterator[Session]:
    """A session inside one open transaction, so SQL NOW() is the same for every statement in the test."""
    connection = db_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        table_names = ", ".join(table.name for table in Base.metadata.sorted_tables)
        connection.execute(text(f"TRUNCATE {table_names}"))
        connection.commit()
        connection.close()


@pytest.fixture
def db_now(db_session: Session) -> datetime:
    """The database's NOW() for this test's transaction; build row timestamps relative to it."""
    return db_session.execute(text("SELECT NOW()")).scalar_one()

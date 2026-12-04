"""Migrations work on a fresh database: the timescaledb extension is created before any hypertable.

Runs Alembic in offline (--sql) mode, which renders the SQL without a database.
"""
import io
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_DIR = Path(__file__).resolve().parents[2]
EXTENSION_SQL = "CREATE EXTENSION IF NOT EXISTS timescaledb"


def _config(buffer: io.StringIO | None = None) -> Config:
    config = Config(output_buffer=buffer) if buffer is not None else Config()
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return config


def _offline_sql() -> str:
    buffer = io.StringIO()
    command.upgrade(_config(buffer), "head", sql=True)
    return buffer.getvalue()


def test_extension_is_created_before_the_first_hypertable() -> None:
    sql = _offline_sql()

    assert EXTENSION_SQL in sql
    assert sql.index(EXTENSION_SQL) < sql.index("CREATE TABLE price_ohlcv")
    assert sql.index(EXTENSION_SQL) < sql.index("create_hypertable(")


def test_revisions_form_one_line_ending_at_0004() -> None:
    script = ScriptDirectory.from_config(_config())

    assert script.get_heads() == ["0004"]
    assert [rev.revision for rev in script.walk_revisions()] == ["0004", "0003", "0002", "0001"]

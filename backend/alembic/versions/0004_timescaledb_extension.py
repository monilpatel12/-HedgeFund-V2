"""Ensure the timescaledb extension exists

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04

Records the extension as an explicit schema step. On a fresh database it is
already present by the time this runs: alembic/env.py creates it before any
revision, because 0001 (already applied, so not editable) calls
create_hypertable() and needs it first.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")


def downgrade() -> None:
    # Never drop the extension: every hypertable depends on it.
    pass

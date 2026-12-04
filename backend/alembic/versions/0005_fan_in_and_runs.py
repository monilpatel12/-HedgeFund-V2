"""Partial committee results and the opportunity_runs table

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-04

- cio_decisions.is_partial and cio_decisions.missing_personas record a committee
  that ran without every persona (fan-in timeout).
- opportunity_runs holds one row per analysed opportunity: the idempotency key
  (unique), its status and, for a failed run, the reason. It is a plain table,
  not a hypertable, so the key can be unique on its own.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "cio_decisions",
        sa.Column("is_partial", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("cio_decisions", sa.Column("missing_personas", sa.Text(), nullable=True))

    op.create_table(
        "opportunity_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("opportunity_id", sa.String(100), nullable=False),
        sa.Column("ticker", sa.String(20), nullable=False),
        sa.Column("trading_day", sa.Date(), nullable=False),
        sa.Column("signal_types", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("missing_personas", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key", name="uq_opportunity_runs_idempotency_key"),
        sa.UniqueConstraint("opportunity_id", name="uq_opportunity_runs_opportunity_id"),
    )
    op.create_index("ix_opportunity_runs_ticker_trading_day", "opportunity_runs", ["ticker", "trading_day"])


def downgrade() -> None:
    op.drop_index("ix_opportunity_runs_ticker_trading_day", table_name="opportunity_runs")
    op.drop_table("opportunity_runs")
    op.drop_column("cio_decisions", "missing_personas")
    op.drop_column("cio_decisions", "is_partial")

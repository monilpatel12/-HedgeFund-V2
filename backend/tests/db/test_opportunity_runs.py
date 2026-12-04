"""opportunity_runs enforces one analysis per idempotency key in the database (migration 0005)."""
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import engine
from app.db.models import OpportunityRun
from app.tasks import analyse_opportunity as ao
from tests.factories import make_signal

pytestmark = pytest.mark.db

OPPORTUNITY = {
    "ticker": "AAA",
    "signals": [make_signal("volume_spike", 0.6, ticker="AAA"), make_signal("price_breakout", 0.5, ticker="AAA")],
    "detected_at": "2026-12-04T15:30:00+00:00",
}


@pytest.fixture
def shared_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    """Point the task's SyncSessionLocal at the test transaction (commit becomes flush)."""

    @contextmanager
    def session_local() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(engine, "SyncSessionLocal", session_local)
    monkeypatch.setattr(db_session, "commit", db_session.flush)
    return db_session


def test_the_same_key_is_claimed_once(shared_session: Session) -> None:
    key = ao.idempotency_key(OPPORTUNITY)

    assert ao._claim_run(OPPORTUNITY, "AAA:first", key) is True
    assert ao._claim_run(OPPORTUNITY, "AAA:second", key) is False

    rows = shared_session.execute(select(OpportunityRun)).scalars().all()
    assert [(r.opportunity_id, r.status, r.signal_types) for r in rows] == [
        ("AAA:first", "running", '["price_breakout", "volume_spike"]'),
    ]


def test_finish_run_records_the_status_and_missing_personas(shared_session: Session) -> None:
    ao._claim_run(OPPORTUNITY, "AAA:first", ao.idempotency_key(OPPORTUNITY))

    ao._finish_run("AAA:first", "partial", ["soros"])

    row = shared_session.execute(select(OpportunityRun)).scalar_one()
    assert (row.status, row.missing_personas, row.reason) == ("partial", '["soros"]', None)
    assert row.finished_at is not None

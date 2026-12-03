from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import NewsItem
from app.signals.detectors.news_catalyst import NEWS_CATALYST_KEYWORDS, detect_news_catalyst
from tests.factories import insert_rows, news_row

pytestmark = pytest.mark.db

TICKER = "AAA"
OTHER = "BBB"
DEFAULT_KEYWORDS = ["earnings", "surprise", "partnership", "acquisition", "FDA", "approval", "revenue", "upgrade"]


def add_news(session: Session, ticker: str, now: datetime, *headlines: str | None, hours_ago: float = 1) -> None:
    rows = [news_row(ticker, now - timedelta(hours=hours_ago, minutes=i), h) for i, h in enumerate(headlines)]
    insert_rows(session, NewsItem, rows)


def test_default_keywords() -> None:
    assert NEWS_CATALYST_KEYWORDS == get_settings().news_catalyst_keywords == DEFAULT_KEYWORDS


# --- Triggers and score ---


def test_one_matching_article(db_session: Session, db_now: datetime) -> None:
    insert_rows(db_session, NewsItem, [news_row(TICKER, db_now - timedelta(hours=12), "Company beats earnings")])

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["signal_type"] == "news_catalyst"
    assert signal["ticker"] == TICKER
    assert signal["detail"]["recent_articles"] == 1
    assert signal["detail"]["hours_since_latest"] == pytest.approx(12.0)
    # base min(1 / 3, 1) times recency decay (1 - 12 / 48)
    assert signal["score"] == pytest.approx(1 / 3 * 0.75)


def test_three_fresh_articles_score_one(db_session: Session, db_now: datetime) -> None:
    insert_rows(
        db_session,
        NewsItem,
        [news_row(TICKER, db_now - timedelta(minutes=m), f"Revenue update {m}") for m in (0, 1, 2)],
    )

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["recent_articles"] == 3
    assert signal["score"] == pytest.approx(1.0)


def test_recency_uses_the_latest_matching_article(db_session: Session, db_now: datetime) -> None:
    insert_rows(
        db_session,
        NewsItem,
        [
            news_row(TICKER, db_now - timedelta(hours=40), "FDA approval"),
            news_row(TICKER, db_now - timedelta(hours=24), "Acquisition talks"),
        ],
    )

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["hours_since_latest"] == pytest.approx(24.0)
    assert signal["score"] == pytest.approx(2 / 3 * 0.5)


def test_recency_decay_has_a_floor_of_0_2(db_session: Session, db_now: datetime) -> None:
    insert_rows(db_session, NewsItem, [news_row(TICKER, db_now - timedelta(hours=46), "Earnings call")])

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["score"] == pytest.approx(1 / 3 * 0.2)


def test_future_dated_articles_score_above_one(db_session: Session, db_now: datetime) -> None:
    # NOTE: hours_since_latest goes negative for articles timestamped after NOW() (provider clock
    # skew or timezone errors), so the decay exceeds 1 and the score leaves the documented 0..1
    # range (app/signals/detectors/news_catalyst.py:30, 56-57).
    insert_rows(
        db_session,
        NewsItem,
        [news_row(TICKER, db_now + timedelta(hours=24) - timedelta(minutes=m), f"Earnings {m}") for m in (0, 1, 2)],
    )

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["hours_since_latest"] == pytest.approx(-24.0)
    assert signal["score"] == pytest.approx(1.5)


# --- Keyword matching ---


@pytest.mark.parametrize("keyword", DEFAULT_KEYWORDS)
def test_each_default_keyword_matches(db_session: Session, db_now: datetime, keyword: str) -> None:
    add_news(db_session, TICKER, db_now, f"Company news: {keyword} today")

    assert detect_news_catalyst(db_session, TICKER) is not None


@pytest.mark.parametrize(
    "headline",
    ["EARNINGS BEAT", "fda clears drug", "Fda Clears Drug", "Q3 Revenue Up", "Analyst UPGRADE"],
)
def test_matching_is_case_insensitive(db_session: Session, db_now: datetime, headline: str) -> None:
    add_news(db_session, TICKER, db_now, headline)

    assert detect_news_catalyst(db_session, TICKER) is not None


def test_keywords_match_inside_longer_words(db_session: Session, db_now: datetime) -> None:
    add_news(db_session, TICKER, db_now, "Analyst upgrades the stock")

    assert detect_news_catalyst(db_session, TICKER) is not None


def test_substring_match_gives_false_positives(db_session: Session, db_now: datetime) -> None:
    # NOTE: ILIKE '%approval%' also matches "disapproval", so negative news counts as a catalyst
    # (app/signals/detectors/news_catalyst.py:20-22).
    add_news(db_session, TICKER, db_now, "Shareholders voice disapproval of the board")

    assert detect_news_catalyst(db_session, TICKER) is not None


def test_headline_without_a_keyword_does_not_trigger(db_session: Session, db_now: datetime) -> None:
    add_news(db_session, TICKER, db_now, "Company hosts annual picnic")

    assert detect_news_catalyst(db_session, TICKER) is None


def test_keyword_only_in_the_summary_does_not_trigger(db_session: Session, db_now: datetime) -> None:
    insert_rows(
        db_session,
        NewsItem,
        [news_row(TICKER, db_now - timedelta(hours=1), "Company update", summary="Record earnings and revenue")],
    )

    assert detect_news_catalyst(db_session, TICKER) is None


def test_null_headline_does_not_trigger(db_session: Session, db_now: datetime) -> None:
    add_news(db_session, TICKER, db_now, None)

    assert detect_news_catalyst(db_session, TICKER) is None


def test_only_matching_articles_are_counted(db_session: Session, db_now: datetime) -> None:
    add_news(db_session, TICKER, db_now, "Earnings beat", "Company picnic", "New CEO named")

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["recent_articles"] == 1


# --- 48-hour window (not enough recent history) ---


def test_no_articles(db_session: Session) -> None:
    assert detect_news_catalyst(db_session, TICKER) is None


def test_article_exactly_48_hours_old_is_in_the_window(db_session: Session, db_now: datetime) -> None:
    insert_rows(db_session, NewsItem, [news_row(TICKER, db_now - timedelta(hours=48), "Earnings beat")])

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["hours_since_latest"] == pytest.approx(48.0)
    assert signal["score"] == pytest.approx(1 / 3 * 0.2)


def test_article_older_than_48_hours_is_outside_the_window(db_session: Session, db_now: datetime) -> None:
    insert_rows(db_session, NewsItem, [news_row(TICKER, db_now - timedelta(hours=48, seconds=1), "Earnings beat")])

    assert detect_news_catalyst(db_session, TICKER) is None


# --- Other tickers ---


def test_other_tickers_articles_are_ignored(db_session: Session, db_now: datetime) -> None:
    add_news(db_session, OTHER, db_now, "Earnings beat", "FDA approval", "Acquisition")

    assert detect_news_catalyst(db_session, TICKER) is None


def test_count_is_per_ticker(db_session: Session, db_now: datetime) -> None:
    add_news(db_session, TICKER, db_now, "Earnings beat")
    add_news(db_session, OTHER, db_now, "Earnings beat", "FDA approval")

    signal = detect_news_catalyst(db_session, TICKER)

    assert signal is not None
    assert signal["detail"]["recent_articles"] == 1

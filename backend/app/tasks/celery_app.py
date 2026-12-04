from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging, worker_ready

from app.core.config import get_settings
from app.core.logging import configure_logging

REDIS_URL = get_settings().redis_url.get_secret_value()
SCAN_INTERVAL = get_settings().scan_interval_seconds

app = Celery(
    "hedgefund",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=[
        "app.tasks.ingest_price",
        "app.tasks.ingest_fundamentals",
        "app.tasks.ingest_insider",
        "app.tasks.ingest_news",
        "app.tasks.ingest_macro",
        "app.tasks.scan_market",
        "app.tasks.analyse_opportunity",
        "app.tasks.llm_health_check",
    ],
)

app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    beat_schedule={
        "ingest-price": {
            "task": "app.tasks.ingest_price.run",
            "schedule": 300,  # every 5 minutes
        },
        "ingest-fundamentals": {
            "task": "app.tasks.ingest_fundamentals.run",
            "schedule": crontab(hour=6, minute=0),  # daily at 06:00 UTC
        },
        "ingest-insider": {
            "task": "app.tasks.ingest_insider.run",
            "schedule": crontab(hour=7, minute=0),  # daily at 07:00 UTC
        },
        "ingest-news": {
            "task": "app.tasks.ingest_news.run",
            "schedule": 900,  # every 15 minutes
        },
        "ingest-macro": {
            "task": "app.tasks.ingest_macro.run",
            "schedule": 900,  # every 15 minutes — same as news
        },
        "scan-market": {
            "task": "app.tasks.scan_market.run",
            "schedule": SCAN_INTERVAL,  # default 900s, configurable via SCAN_INTERVAL_SECONDS
        },
        "llm-health-check": {
            "task": "app.tasks.llm_health_check.run",
            "schedule": 6 * 3600,  # every 6 hours
        },
    },
)


@setup_logging.connect
def _configure_celery_logging(**_kwargs) -> None:
    """Use the app's logging setup in the worker and in beat (connecting this stops Celery's own)."""
    configure_logging()


@worker_ready.connect
def start_consume_queue(sender, **kwargs):
    """Auto-start the BLPOP consumer when a Celery worker comes online."""
    app.send_task("app.tasks.analyse_opportunity.consume_queue")

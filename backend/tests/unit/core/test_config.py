import json

import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings

DEFAULT_WATCHLIST = [
    "SMR", "OKLO", "LEU", "NNE", "VST", "IONQ", "RGTI", "QUBT", "PLTR", "RKLB",
    "SMCI", "VRT", "CRSP", "FSLR", "CCJ", "LUNR", "ANET", "NBIS", "HIMS", "KULR",
]

DEFAULT_FALLBACK_CHAIN = [
    ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
    ("nvidia", "minimaxai/minimax-m3.1-flash"),
    ("google", "gemini-4-hydrogen"),
    ("google", "gemini-3.8-flash"),
    ("google", "gemini-3.5-flash-lite"),
]


@pytest.fixture
def make_settings(monkeypatch: pytest.MonkeyPatch):
    def _make(**env: str) -> Settings:
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Settings()  # type: ignore[call-arg]

    return _make


# --- Defaults ---


def test_defaults(make_settings) -> None:
    s = make_settings()

    assert s.redis_url == "redis://redis:6379/0"
    assert s.postgres_password is None
    assert s.watchlist == DEFAULT_WATCHLIST
    assert s.scan_interval_seconds == 900
    assert s.signal_quality_gate == 0.35
    assert s.opportunity_dedup_ttl_seconds == 3600
    assert s.min_insider_cluster_size == 2
    assert s.insider_cluster_window_days == 30
    assert s.volume_zscore_threshold == 2.0
    assert s.gap_threshold == 0.03
    assert s.sector_map == {}
    assert s.sector_momentum_threshold == 0.02
    assert s.sector_min_coverage == 0.6
    assert s.agent_variance_threshold == 8.0
    assert s.agent_provider == "nvidia"
    assert s.agent_model == "moonshotai/kimi-k3.1-pro"
    assert s.llm_daily_cap_usd == 1.00
    assert s.llm_monthly_cap_usd == 18.00
    assert s.llm_call_timeout_seconds == 60.0
    assert s.llm_cooldown_default_seconds == 60.0
    assert s.llm_breaker_failures == 3
    assert s.llm_breaker_open_seconds == 120.0
    assert s.llm_unavailable_hours == 6.0
    assert s.llm_limiter_max_wait_seconds == 60.0
    assert s.llm_max_concurrency == 4
    assert s.fallback_models == DEFAULT_FALLBACK_CHAIN


@pytest.mark.parametrize("provider", ["deepseek", "openrouter", "nvidia", "google"])
def test_api_keys_default_to_none(make_settings, provider: str) -> None:
    assert make_settings().api_key_for(provider) is None


@pytest.mark.parametrize("role", ["persona", "extractor", "explainer", "summarizer"])
def test_role_overrides_default_to_none(make_settings, role: str) -> None:
    assert make_settings().model_for_role(role) is None


def test_default_caps_stay_under_the_monthly_budget(make_settings) -> None:
    s = make_settings()

    assert s.llm_monthly_cap_usd <= 20.0
    assert s.llm_daily_cap_usd * 31 > s.llm_monthly_cap_usd  # the monthly cap is the binding one


def test_get_settings_is_cached_until_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    first = get_settings()
    monkeypatch.setenv("SCAN_INTERVAL_SECONDS", "60")

    assert get_settings() is first
    assert get_settings().scan_interval_seconds == 900

    get_settings.cache_clear()
    assert get_settings().scan_interval_seconds == 60


def test_settings_are_frozen(make_settings) -> None:
    s = make_settings()

    with pytest.raises(ValidationError):
        s.scan_interval_seconds = 1  # type: ignore[misc]


def test_env_names_are_case_insensitive(make_settings) -> None:
    assert make_settings(scan_interval_seconds="120").scan_interval_seconds == 120


# --- Watchlist ---


def test_watchlist_is_trimmed_and_drops_empty_entries(make_settings) -> None:
    assert make_settings(WATCHLIST=" AAPL, MSFT ,,SHOP.TO, ").watchlist == ["AAPL", "MSFT", "SHOP.TO"]


def test_watchlist_keeps_case_and_duplicates(make_settings) -> None:
    # NOTE: no normalization or de-duplication; "aapl" and "AAPL" are scanned as two tickers.
    # Ticker validation is Phase 5 (app/core/config.py:124-125).
    assert make_settings(WATCHLIST="aapl,AAPL,AAPL").watchlist == ["aapl", "AAPL", "AAPL"]


@pytest.mark.parametrize("raw", ["", " , ,"])
def test_empty_watchlist(make_settings, raw: str) -> None:
    assert make_settings(WATCHLIST=raw).watchlist == []


# --- News keywords ---


def test_default_news_keywords(make_settings) -> None:
    assert make_settings().news_catalyst_keywords == [
        "earnings", "surprise", "partnership", "acquisition", "FDA", "approval", "revenue", "upgrade",
    ]


def test_news_keywords_from_env(make_settings) -> None:
    s = make_settings(NEWS_CATALYST_KEYWORDS=" merger ,, guidance ")

    assert s.news_catalyst_keywords == ["merger", "guidance"]


def test_news_keywords_are_not_escaped(make_settings) -> None:
    # NOTE: keywords are pasted into the news_catalyst SQL as ILIKE literals; nothing here rejects a
    # quote or a % (app/core/config.py:128, app/signals/detectors/news_catalyst.py:20-22).
    assert make_settings(NEWS_CATALYST_KEYWORDS="o'neil,100%").news_catalyst_keywords == ["o'neil", "100%"]


# --- Sector map ---


def test_sector_map_from_json(make_settings) -> None:
    mapping = {"SMR": "nuclear", "OKLO": "nuclear", "IONQ": "quantum"}

    assert make_settings(SECTOR_MAP=json.dumps(mapping)).sector_map == mapping


def test_malformed_sector_map_fails_on_use_not_at_startup(make_settings) -> None:
    # NOTE: SECTOR_MAP is only parsed when the property is read, so a typo starts the app and then
    # fails inside the scan (app/core/config.py:131-133).
    s = make_settings(SECTOR_MAP="{not json")

    with pytest.raises(json.JSONDecodeError):
        _ = s.sector_map


def test_sector_map_that_is_not_an_object_is_returned_as_is(make_settings) -> None:
    # NOTE: the property is typed dict[str, str] but any JSON value is accepted.
    assert make_settings(SECTOR_MAP='["SMR"]').sector_map == ["SMR"]


# --- Signal weights ---


def test_default_signal_weights_sum_to_one(make_settings) -> None:
    weights = make_settings().signal_weights

    assert weights == {
        "volume_spike": 0.25,
        "price_breakout": 0.25,
        "insider_cluster": 0.20,
        "news_catalyst": 0.20,
        "sector_momentum": 0.10,
    }
    assert sum(weights.values()) == pytest.approx(1.0)


def test_signal_weights_from_env(make_settings) -> None:
    s = make_settings(WEIGHT_VOLUME_SPIKE="0.5", WEIGHT_SECTOR_MOMENTUM="0")

    assert s.signal_weights["volume_spike"] == 0.5
    assert s.signal_weights["sector_momentum"] == 0.0


def test_signal_weights_are_not_validated(make_settings) -> None:
    # NOTE: weights need not sum to 1 and may be negative (app/core/config.py:64-68).
    s = make_settings(WEIGHT_VOLUME_SPIKE="-1", WEIGHT_NEWS_CATALYST="5")

    assert s.signal_weights["volume_spike"] == -1.0
    assert s.signal_weights["news_catalyst"] == 5.0


@pytest.mark.parametrize(
    "name", ["WEIGHT_VOLUME_SPIKE", "SCAN_INTERVAL_SECONDS", "LLM_DAILY_CAP_USD", "LLM_CALL_TIMEOUT_SECONDS"],
)
def test_non_numeric_values_are_rejected(make_settings, name: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{name: "lots"})


def test_llm_call_timeout_is_read_from_the_environment(make_settings) -> None:
    assert make_settings(LLM_CALL_TIMEOUT_SECONDS="12.5").llm_call_timeout_seconds == 12.5


@pytest.mark.parametrize("value", ["0", "-5"])
def test_llm_call_timeout_must_be_positive(make_settings, value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(LLM_CALL_TIMEOUT_SECONDS=value)


@pytest.mark.parametrize(
    "name",
    ["LLM_COOLDOWN_DEFAULT_SECONDS", "LLM_BREAKER_FAILURES", "LLM_BREAKER_OPEN_SECONDS", "LLM_UNAVAILABLE_HOURS"],
)
def test_failover_settings_must_be_positive(make_settings, name: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{name: "0"})


def test_limiter_settings_are_validated(make_settings) -> None:
    assert make_settings(LLM_LIMITER_MAX_WAIT_SECONDS="0").llm_limiter_max_wait_seconds == 0.0
    assert make_settings(LLM_MAX_CONCURRENCY="10").llm_max_concurrency == 10
    with pytest.raises(ValidationError):
        make_settings(LLM_MAX_CONCURRENCY="0")
    with pytest.raises(ValidationError):
        make_settings(LLM_LIMITER_MAX_WAIT_SECONDS="-1")


def test_failover_settings_are_read_from_the_environment(make_settings) -> None:
    s = make_settings(
        LLM_COOLDOWN_DEFAULT_SECONDS="30", LLM_BREAKER_FAILURES="5",
        LLM_BREAKER_OPEN_SECONDS="300", LLM_UNAVAILABLE_HOURS="1.5",
    )

    assert (s.llm_cooldown_default_seconds, s.llm_breaker_failures) == (30.0, 5)
    assert (s.llm_breaker_open_seconds, s.llm_unavailable_hours) == (300.0, 1.5)


# --- Fallback model list and role overrides ---


def test_fallback_models_parse_and_trim(make_settings) -> None:
    s = make_settings(LLM_FALLBACK_MODELS=" nvidia : minimaxai/minimax-m3.1-flash , , google:gemini-3.8-flash,")

    assert s.fallback_models == [("nvidia", "minimaxai/minimax-m3.1-flash"), ("google", "gemini-3.8-flash")]


def test_fallback_model_ids_may_contain_colons(make_settings) -> None:
    s = make_settings(LLM_FALLBACK_MODELS="openrouter:nvidia/nemotron-3-super-120b-a12b:free")

    assert s.fallback_models == [("openrouter", "nvidia/nemotron-3-super-120b-a12b:free")]


def test_empty_fallback_list(make_settings) -> None:
    assert make_settings(LLM_FALLBACK_MODELS="").fallback_models == []


@pytest.mark.parametrize("raw", ["nvidia", "nvidia:", ":model", "openai:gpt-4o", "NVIDIA:model"])
def test_malformed_fallback_entry_raises_on_use(make_settings, raw: str) -> None:
    s = make_settings(LLM_FALLBACK_MODELS=raw)  # startup is unaffected

    with pytest.raises(ValueError, match="provider:model"):
        _ = s.fallback_models


def test_role_override(make_settings) -> None:
    s = make_settings(LLM_MODEL_EXPLAINER="google:gemini-3.8-flash", LLM_MODEL_SUMMARIZER="  ")

    assert s.model_for_role("explainer") == ("google", "gemini-3.8-flash")
    assert s.model_for_role("summarizer") is None


def test_malformed_role_override_raises_on_use(make_settings) -> None:
    s = make_settings(LLM_MODEL_PERSONA="gemini-3.8-flash")

    with pytest.raises(ValueError, match="provider:model"):
        s.model_for_role("persona")


# --- api_key_for ---


@pytest.mark.parametrize(
    ("provider", "env_name"),
    [
        ("deepseek", "DEEPSEEK_API_KEY"),
        ("openrouter", "OPENROUTER_API_KEY"),
        ("nvidia", "NVIDIA_API_KEY"),
        ("google", "GEMINI_API_KEY"),
    ],
)
def test_api_key_for_each_provider(make_settings, provider: str, env_name: str) -> None:
    assert make_settings(**{env_name: f"key-for-{provider}"}).api_key_for(provider) == f"key-for-{provider}"


def test_empty_key_gives_none(make_settings) -> None:
    assert make_settings(NVIDIA_API_KEY="").api_key_for("nvidia") is None


def test_whitespace_key_is_returned_as_is(make_settings) -> None:
    # NOTE: a key of only spaces is not treated as missing, so the wrapper builds a client and the
    # failure surfaces later as a provider 401 (app/core/config.py:175).
    assert make_settings(NVIDIA_API_KEY="   ").api_key_for("nvidia") == "   "


@pytest.mark.parametrize("provider", ["openai", "", "NVIDIA"])
def test_unknown_provider_raises(make_settings, provider: str) -> None:
    with pytest.raises(ValueError, match="Unknown provider"):
        make_settings().api_key_for(provider)


# --- Validation ---


@pytest.mark.parametrize("value", ["openai", "anthropic", "NVIDIA", ""])
def test_invalid_agent_provider_is_rejected(make_settings, value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(AGENT_PROVIDER=value)


@pytest.mark.parametrize("value", ["deepseek", "openrouter", "nvidia", "google"])
def test_valid_agent_providers(make_settings, value: str) -> None:
    assert make_settings(AGENT_PROVIDER=value).agent_provider == value


def test_missing_database_url_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(ValidationError, match="database_url"):
        Settings()  # type: ignore[call-arg]


def test_missing_database_url_raises_through_get_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()

    with pytest.raises(ValidationError):
        get_settings()


# --- Secrets are not shown ---

SECRETS = {
    "DATABASE_URL": "postgresql+asyncpg://hedge:db-secret-123@db:5432/hedgefund",
    "POSTGRES_PASSWORD": "pg-secret-456",
    "NVIDIA_API_KEY": "nvapi-secret-789",
    "GEMINI_API_KEY": "gemini-secret-abc",
    "DEEPSEEK_API_KEY": "deepseek-secret-ghi",
    "OPENROUTER_API_KEY": "or-secret-jkl",
    "MASSIVE_API_KEY": "massive-secret-mno",
    "FMP_API_KEY": "fmp-secret-pqr",
}


@pytest.mark.parametrize(
    "render",
    [str, repr, lambda s: str(s.model_dump()), lambda s: s.model_dump_json()],
    ids=["str", "repr", "model_dump", "model_dump_json"],
)
def test_secrets_are_masked_when_printed(make_settings, render) -> None:
    text = render(make_settings(**SECRETS))

    # Full values, not suffixes: a short suffix such as "def" also matches setting names.
    for secret in ("db-secret-123", *(v for k, v in SECRETS.items() if k != "DATABASE_URL")):
        assert secret not in text


def test_secret_values_are_still_readable_on_purpose(make_settings) -> None:
    s = make_settings(**SECRETS)

    assert s.database_url.get_secret_value() == SECRETS["DATABASE_URL"]
    assert s.api_key_for("nvidia") == SECRETS["NVIDIA_API_KEY"]


def test_redis_password_is_shown_when_printed(make_settings) -> None:
    # NOTE: REDIS_URL is a plain str, so a password in it (redis://:pw@host) is printed with the
    # settings, unlike DATABASE_URL (app/core/config.py:51).
    s = make_settings(REDIS_URL="redis://:redis-secret-xyz@redis:6379/0")

    assert "redis-secret-xyz" in repr(s)

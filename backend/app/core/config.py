"""Central application settings, read from the process environment.

This is the single place that reads configuration. Environment variable names
match the ones the code has always used; pydantic-settings matches them to the
lower_snake_case field names case-insensitively.

Nothing is read at import time. The environment is read and validated on the
first call to get_settings(), and the result is cached for the process.

This module must not import from the rest of the app package, so that any
module (including db.engine and the Celery app) can import it without cycles.
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Literal, Self, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ProviderType = Literal["deepseek", "openrouter", "nvidia", "google"]
LLMRole = Literal["persona", "extractor", "explainer", "summarizer"]

# The persona committee, in display order. The one source for the persona set: fan-out, the
# prompt loader, the demo router and the tests read it from here. Each persona also needs a
# prompt file (agents/personas/<name>.md), a data slice (agents/data_slices.py) and regime
# weights (analysis/committee.py); tests check that those match this list.
PERSONAS: tuple[str, ...] = ("buffett", "cohen", "soros", "ackman")


def _parse_model_ref(entry: str) -> tuple[str, str]:
    """Parse "provider:model" into (provider, model).

    Splits on the first colon only, because model ids may contain one
    (for example "openrouter:nvidia/nemotron-3-super-120b-a12b:free").
    """
    provider, sep, model = entry.strip().partition(":")
    provider, model = provider.strip(), model.strip()
    if not sep or not model or provider not in get_args(ProviderType):
        raise ValueError(
            f"Expected 'provider:model' with provider in {get_args(ProviderType)}, got {entry!r}"
        )
    return provider, model


class Settings(BaseSettings):
    # No env_file: Docker Compose injects the environment via `env_file: .env`.
    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
        frozen=True,
    )

    # --- Infrastructure ---
    database_url: SecretStr
    # Root log level for the API, Celery worker and beat (app/core/logging.py).
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # Secret because the URL may carry a password (redis://:pw@host).
    redis_url: SecretStr = SecretStr("redis://redis:6379/0")
    # Read by docker-compose for the timescaledb service; the app itself uses DATABASE_URL.
    postgres_password: SecretStr | None = None

    # --- Watchlist and scan cadence ---
    watchlist_csv: str = Field(
        default="SMR,OKLO,LEU,NNE,VST,IONQ,RGTI,QUBT,PLTR,RKLB,SMCI,VRT,CRSP,FSLR,CCJ,LUNR,ANET,NBIS,HIMS,KULR",
        validation_alias="WATCHLIST",
    )
    scan_interval_seconds: int = 900

    # --- Signal scoring and gating ---
    signal_quality_gate: float = 0.35
    weight_volume_spike: float = Field(default=0.25, ge=0)
    weight_price_breakout: float = Field(default=0.25, ge=0)
    weight_insider_cluster: float = Field(default=0.20, ge=0)
    weight_news_catalyst: float = Field(default=0.20, ge=0)
    weight_sector_momentum: float = Field(default=0.10, ge=0)
    opportunity_dedup_ttl_seconds: int = 3600

    # --- Signal detectors ---
    min_insider_cluster_size: int = 2
    insider_cluster_window_days: int = 30
    volume_zscore_threshold: float = 2.0
    gap_threshold: float = 0.03
    # A JSON object of ticker -> sector, checked at startup (see _check_sector_map).
    sector_map_json: str = Field(default="{}", validation_alias="SECTOR_MAP")
    sector_momentum_threshold: float = 0.02
    sector_min_coverage: float = 0.6
    news_catalyst_keywords_csv: str = Field(
        default="earnings,surprise,partnership,acquisition,FDA,approval,revenue,upgrade",
        validation_alias="NEWS_CATALYST_KEYWORDS",
    )

    # --- Market calendar ---
    # IANA zone that defines "today" for daily price data (see market_today).
    market_timezone: str = "America/New_York"

    # --- Persona fan-in (app/tasks/analyse_opportunity.py) ---
    # How long after fan-out the committee waits for persona verdicts before deciding on what it has.
    persona_fanin_timeout_seconds: float = Field(default=600.0, gt=0)
    # Fewest verdicts the committee runs on (3 of the 4 personas); capped at the persona count.
    persona_min_quorum: int = Field(default=3, ge=1)

    # --- Committee analysis ---
    agent_variance_threshold: float = 8.0
    # Asymmetric flag (app/analysis/asymmetric.py): BUY must be at least this share of the verdicts
    # received (0.75 = 3 of 4, or 3 of 3 in a partial committee; above 0.5, so BUY is also the
    # majority), and the BUY verdicts must average at least this confidence. At or above the
    # payoff confidence the payoff multiple is "5x-10x", else "3x-5x".
    asymmetric_min_buy_share: float = Field(default=0.75, gt=0.5, le=1.0)
    asymmetric_min_avg_confidence: float = Field(default=70.0, ge=0, le=100)
    asymmetric_high_payoff_confidence: float = Field(default=80.0, ge=0, le=100)
    # CIO risk rating from the committee's confidence standard deviation (app/analysis/cio.py):
    # above very_high -> VERY_HIGH, above high -> HIGH, above medium -> MEDIUM, else LOW.
    # Must be in ascending order (checked below).
    cio_risk_medium_above: float = Field(default=8.0, ge=0)
    cio_risk_high_above: float = Field(default=15.0, ge=0)
    cio_risk_very_high_above: float = Field(default=25.0, ge=0)

    # --- LLM provider and model ---
    agent_provider: ProviderType = "nvidia"
    agent_model: str = "moonshotai/kimi-k3.1-pro"
    deepseek_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    nvidia_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    # Per-request timeout for every LLM call, in seconds.
    llm_call_timeout_seconds: float = Field(default=60.0, gt=0)

    # --- LLM failover (app/llm/gateway.py) ---
    # Cooldown after a 429 that carries no Retry-After header.
    llm_cooldown_default_seconds: float = Field(default=60.0, gt=0)
    # Circuit breaker: this many transient errors (5xx, timeout; every request counts, retries
    # included) within the window put the model in cooldown for llm_breaker_cooldown_seconds.
    llm_breaker_failures: int = Field(default=3, ge=1)
    llm_breaker_window_seconds: float = Field(default=60.0, gt=0)
    llm_breaker_cooldown_seconds: float = Field(default=120.0, gt=0)
    # How long a retired model (404, 410, unknown-model 400) is skipped.
    llm_unavailable_hours: float = Field(default=6.0, gt=0)

    # --- LLM client-side rate limiting (app/llm/limiter.py) ---
    # Longest wait for a rate-limit window, or for a concurrency slot, before giving up.
    llm_limiter_max_wait_seconds: float = Field(default=60.0, ge=0)
    # LLM calls in flight at once across all workers.
    llm_max_concurrency: int = Field(default=4, ge=1)

    # --- LLM spend caps (USD) ---
    llm_daily_cap_usd: float = 1.00
    # Defined only; monthly enforcement arrives with the budget governor in Phase 3.
    llm_monthly_cap_usd: float = 18.00

    # --- LLM routing overrides ("provider:model") ---
    # Not consumed yet: fallback chains and per-role routing use these from Phase 3a onward.
    # Parsed lazily by fallback_models / model_for_role, so a malformed value cannot affect startup.
    # The default is the documented chain after the primary (PROJECT_CONTEXT.md section 12).
    llm_fallback_models: str = (
        "nvidia:nvidia/nemotron-3.5-super-vl-120b-a12b,"
        "nvidia:minimaxai/minimax-m3.1-flash,"
        "google:gemini-4-hydrogen,"
        "google:gemini-3.8-flash,"
        "google:gemini-3.5-flash-lite"
    )
    llm_model_persona: str | None = None
    llm_model_extractor: str | None = None
    llm_model_explainer: str | None = None
    llm_model_summarizer: str | None = None

    # --- Data provider keys (connectors present but unused) ---
    massive_api_key: SecretStr | None = None
    fmp_api_key: SecretStr | None = None

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("sector_map_json")
    @classmethod
    def _check_sector_map(cls, value: str) -> str:
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"SECTOR_MAP is not valid JSON: {exc.msg}") from exc
        if not isinstance(parsed, dict):
            # ValueError, not TypeError: pydantic reports only ValueError as a ValidationError.
            raise ValueError(f"SECTOR_MAP must be a JSON object, got {type(parsed).__name__}")  # noqa: TRY004
        return value

    @field_validator("market_timezone")
    @classmethod
    def _check_market_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"MARKET_TIMEZONE is not a known IANA time zone: {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _check_cio_risk_order(self) -> Self:
        if not self.cio_risk_medium_above <= self.cio_risk_high_above <= self.cio_risk_very_high_above:
            raise ValueError(
                "CIO risk cutoffs must ascend: CIO_RISK_MEDIUM_ABOVE <= CIO_RISK_HIGH_ABOVE "
                "<= CIO_RISK_VERY_HIGH_ABOVE"
            )
        return self

    @property
    def watchlist(self) -> list[str]:
        return [t.strip() for t in self.watchlist_csv.split(",") if t.strip()]

    @property
    def news_catalyst_keywords(self) -> list[str]:
        return [kw.strip() for kw in self.news_catalyst_keywords_csv.split(",") if kw.strip()]

    @property
    def sector_map(self) -> dict[str, str]:
        return json.loads(self.sector_map_json)

    def market_today(self, now: datetime | None = None) -> date:
        """Today's date in MARKET_TIMEZONE, independent of the machine's time zone."""
        return (now or datetime.now(UTC)).astimezone(ZoneInfo(self.market_timezone)).date()

    @property
    def signal_weights(self) -> dict[str, float]:
        return {
            "volume_spike": self.weight_volume_spike,
            "price_breakout": self.weight_price_breakout,
            "insider_cluster": self.weight_insider_cluster,
            "news_catalyst": self.weight_news_catalyst,
            "sector_momentum": self.weight_sector_momentum,
        }

    @property
    def fallback_models(self) -> list[tuple[str, str]]:
        """LLM_FALLBACK_MODELS as an ordered list of (provider, model). Raises ValueError if malformed."""
        return [_parse_model_ref(e) for e in self.llm_fallback_models.split(",") if e.strip()]

    def model_for_role(self, role: LLMRole) -> tuple[str, str] | None:
        """The LLM_MODEL_<ROLE> override as (provider, model), or None if unset. Raises ValueError if malformed."""
        raw = {
            "persona": self.llm_model_persona,
            "extractor": self.llm_model_extractor,
            "explainer": self.llm_model_explainer,
            "summarizer": self.llm_model_summarizer,
        }[role]
        return _parse_model_ref(raw) if raw and raw.strip() else None

    def api_key_for(self, provider: str) -> str | None:
        """Return the API key for an LLM provider, or None if it is unset, empty or only whitespace.

        Raises ValueError for a provider that has no key setting.
        """
        keys: dict[str, SecretStr | None] = {
            "deepseek": self.deepseek_api_key,
            "openrouter": self.openrouter_api_key,
            "nvidia": self.nvidia_api_key,
            "google": self.gemini_api_key,
        }
        if provider not in keys:
            raise ValueError(f"Unknown provider: {provider}")
        secret = keys[provider]
        if secret is None or not secret.get_secret_value().strip():
            return None
        return secret.get_secret_value()


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # required fields come from the environment

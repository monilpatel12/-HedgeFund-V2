# Findings backlog

Issues found by the Phase 1 and 2 reviews and tests. Each one is assigned to the phase that fixes it, so nothing gets lost in chat. Tests that record the current behavior carry a `# NOTE:` comment; when an item is fixed, flip its test.

Suggested location: `docs/phases/findings-backlog.md`

## Fix now (prompt 2.6)
- price_breakout computes its 20-day window and `LIMIT 1` in one query, so on a hypertable it only sees the newest 7-day chunk (`signals/detectors/price_breakout.py:16-36`).

## Phase 3a: LLM gateway [DONE]
- [DONE] Unpriced models record $0.00 and bypass the cap (`llm/spend_tracker.py:57-64`). Fail closed: require a catalog entry.
- [DONE] Budget check uses a fixed $0.005 estimate and is not atomic, so parallel calls can overshoot (`llm/wrapper.py:121,144-151`). Reserve, then settle.
- [DONE] LLM_MONTHLY_CAP_USD is defined but never enforced.
- [DONE] Missing API key is reported as a generic "API error" (`wrapper.py:155-171`).
- [DONE] Parsed path reads the first choice unchecked, so an empty response raises a bare IndexError (`wrapper.py:325`).
- [DONE] `default_params` copy is shallow (nested `extra_body` is shared), and a param named max_tokens, model or messages would collide (`wrapper.py:117`).
- [DONE] A new AsyncOpenAI client is built per call and never closed. Close each client in `finally`.
- [DONE] `llm_call_with_persona` is unused. Delete it.
- [DONE] The provider's 8,000 tokens-per-minute limit is below a persona-sized request, so the limiter always skipped its two chain models. Groq removed.

## Phase 3b: Pipeline reliability and config hardening
- [DONE] Fan-in has no timeout or partial result; no idempotency for duplicate opportunities. (Fan-in deadline with quorum, partial results recorded; idempotency key in Redis and `opportunity_runs`.)
- [DONE] Ten Redis clients still use plain `from_url` without explicit timeouts (graph.py:55, scan_market.py:41, ingest_macro.py:31, analyse_opportunity.py x4, routers/pipeline.py, events.py, demo.py). Use the shared helper.
- [DONE] Most dependencies in requirements.txt are unpinned. Pin or lock them.
- [DONE] Logging is not configured (`app/core/logging.py`, `LOG_LEVEL`).
- [DONE] Compose startup ordering fails on a fresh volume (one-shot `migrate` service; services wait on healthchecks, not on the api).
- [DONE] SQL is built from strings in `detectors/insider_cluster.py:19` and `news_catalyst.py:25`. Use bound parameters.
- [DONE] Migrations never create the TimescaleDB extension. Add `CREATE EXTENSION IF NOT EXISTS`. (`alembic/env.py` hook plus 0004.)
- [DONE] Scorer raises KeyError on an unknown signal type (`signals/scorer.py:32`). Now logged with weight 0.
- [DONE] Config: REDIS_URL should be a SecretStr; validate signal weights (non-negative); parse SECTOR_MAP at startup and require an object; treat a whitespace-only API key as unset.
- [DONE] `date.today()` depends on the machine timezone (`tasks/backfill_history.py:62`, `tasks/ingest_price.py:26`). Now MARKET_TIMEZONE.

## Phase 4: Four personas and committee logic
- First, a diagnostic: `partition_for_persona` filters nothing on real snapshots and is reportedly not called in production. Trace where persona data is actually partitioned and prove with a test that, for example, Buffett's prompt contains no news.
- Partitioner uses a denylist, so unknown keys (including `composite_score`) reach every persona. Switch to an allowlist.
- Consensus needs a fixed 4 votes; with 4 personas only unanimity counts. Use a majority of the verdicts received.
- Conviction ignores vote direction (a 90% PASS committee can get MONITOR). Make it direction-aware.
- Asymmetric flag fires on 3 of 7 votes; redefine for 4.
- Tie for second place is broken by dictionary order; chaos keywords match inside words ("war" in "software"); `round()` uses half-to-even at tier edges.
- Variance flags committees of 0 or 1 verdicts as "converged sycophantically".
- CIO risk cutoffs (8, 15, 25) are hardcoded; dead `StatisticsError` branch (`cio.py:88-90`).
- Chaos regime never triggers in practice. Wire it or remove it.

## Phase 5: Ticker model
- Watchlist is not uppercased or de-duplicated (`aapl` and `AAPL` are two tickers).

## Phase 8: News integration
- `news_items` and `insider_trades` have primary key (timestamp, ticker), so same-timestamp items collide. Add a source id or hash.
- Sentiment column is never populated.

## Phase 9: Detectors, intraday, cadence
- volume_spike: the latest day is inside its own baseline; no minimum history.
- price_breakout: no minimum history (2 rows can "break out").
- news_catalyst: keywords match inside words ("disapproval"); an article dated in the future scores above 1.
- sector_momentum: SECTOR_MAP defaults to `{}` so it never fires; the sector median includes the ticker itself.
- insider_cluster: `trade_type` must be exactly lowercase `buy`.
- Detectors read the database clock (`NOW()`); add an `as_of` parameter.
- Scorer averages instead of adding, so a weak second signal can lower the score.

## Phase 12: Ticker Brief
- CIO `suggested_allocation_pct` and INVEST are advice-shaped, and allocation ignores a PASS verdict (`cio.py:52-66`). Remove or reframe.

## Cleanup (any quiet moment)
- Unused imports: agents/partitioner.py, routers/pipeline.py (3), tasks/ingest_news.py (2); f-strings without placeholders in routers/demo.py.
- 8 mypy errors in app/ (yfinance_connector.py, fmp.py, pipeline.py, demo.py, wrapper.py).
- Deprecated pydantic `json_encoders` in `schemas/financial.py:23`.
- `raise` inside `except` without `from` (`analyse_opportunity.py:198`, `ingest_macro.py:57`); `d != d` NaN check in `yfinance_connector.py:27`; four unneeded `# noqa: BLE001`.
- Remove ruff per-file ignores as files get cleaned. [DONE] Pin the TimescaleDB image tag in CI (2.26.1-pg16). Add a path filter so frontend-only pushes skip backend CI.

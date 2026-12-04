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

## Phase 3b: Pipeline reliability and config hardening [DONE]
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

## Carried over from the Phase 3b roadmap (not in prompts 3b.1 to 3b.5; assign when planning Phase 4)
- Safer queue consumer: `consume_queue` is a never-ending Celery task that holds one worker slot forever. Run it as its own process or service.
- `/health` only says the process is up. Add readiness (database, Redis, migrations at head).
- Retry and error events: only `ANALYSIS_FAILED` was added. Publish persona failures and retries too.
- Split `tasks/analyse_opportunity.py` (now about 830 lines) into focused modules; keep the Celery tasks thin.

## Phase 4: Four personas and committee logic [DONE]
- [DONE 4.3: 4 personas fit `LLM_MAX_CONCURRENCY=4`; the 4.5 run fanned out 4 of 4 with no Celery retries. Per-role queueing remains an option if personas ever outnumber the concurrency cap] Found in the first end-to-end run (3b.5): 7 personas fan out against `LLM_MAX_CONCURRENCY=4`. A persona that waits more than `LLM_LIMITER_MAX_WAIT_SECONDS` (60 s) for a concurrency slot raises `AllModelsUnavailableError` (`concurrency_timeout`) and spends one of its 3 Celery retries (2 of 7 did). Under load this can exhaust retries and give partial results. Four personas reduce it; also consider queueing persona tasks per role instead of failing on the slot wait.
- [DONE 4.1: `tests/unit/agents/test_persona_input_trace.py`] First, a diagnostic: `partition_for_persona` filters nothing on real snapshots and is reportedly not called in production. Trace where persona data is actually partitioned and prove with a test that, for example, Buffett's prompt contains no news.
- [DONE 4.2: `agents/data_slices.py` allowlist, applied in `render_persona`] Partitioner uses a denylist, so unknown keys (including `composite_score`) reach every persona. Switch to an allowlist.
- [DONE 4.4: strict majority of the verdicts received, else SPLIT] Consensus needs a fixed 4 votes; with 4 personas only unanimity counts. Use a majority of the verdicts received.
- [DONE 4.4: BUY +1, PASS -1, HOLD and WAIT 0, floored at 0] Conviction ignores vote direction (a 90% PASS committee can get MONITOR). Make it direction-aware.
- [DONE 4.4: BUY share >= 0.75 and average >= 70, from config] Asymmetric flag fires on 3 of 7 votes; redefine for 4.
- [DONE 4.4: ranked by votes, total confidence, then BUY, HOLD, PASS, WAIT; whole-word regex; round half up] Tie for second place is broken by dictionary order; chaos keywords match inside words ("war" in "software"); `round()` uses half-to-even at tier edges.
- [DONE 4.4: check skipped below 2 verdicts] Variance flags committees of 0 or 1 verdicts as "converged sycophantically".
- [DONE 4.5: `CIO_RISK_*_ABOVE` settings; branch removed] CIO risk cutoffs (8, 15, 25) are hardcoded; dead `StatisticsError` branch (`cio.py:88-90`).
- [DONE 4.5: removed; no detector emits a chaos signal and headlines never reach `detect_regime`] Chaos regime never triggers in practice. Wire it or remove it.
- [DONE 4.6: prompts rewritten to their slices, version 1.2.0, tested in `tests/unit/agents/test_persona_prompts.py`] Persona prompts contradicted their data slices (Cohen and Ackman told they had no news or insider data, Soros told he had news), and only Soros offered WAIT. All four now offer BUY, HOLD, PASS and WAIT with one shared meaning.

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
- The variance threshold (`AGENT_VARIANCE_THRESHOLD`, 8.0 confidence points standard deviation) was set for 7 personas; recalibrate it for 4. `MINIMUM_VARIANCE_THRESHOLD` in `analysis/variance.py` is read once at import time, so a settings change after import (or a test override) is ignored; read it from `get_settings()` at call time.
- Reconsider a chaos (crisis) regime once intraday and macro data exist (removed in 4.5 because nothing could trigger it): it needs a real source, such as a market-wide drawdown, a VIX spike or a macro shock detector, not keywords in per-ticker headlines, which are untrusted text.

## Phase 11: Prompt-injection defenses
- Raw news text (headlines and summaries, untrusted) still goes into the persona SYSTEM prompt through `{{data_context_json}}` for every persona whose slice includes `news` (Cohen, Ackman). The 4.6 prompts only tell the model it is untrusted; move it out of the system prompt, delimit it and add the quarantine step (`PROJECT_CONTEXT.md` section 11.3). `tests/unit/agents/test_persona_input_trace.py` pins the current behaviour with a `# NOTE:`.

## Phase 12: Ticker Brief
- Partial committee results are stored (`cio_decisions.is_partial`, `missing_personas`) and sent in `DECISION_MADE`, but `/api/v1/opportunities` does not return them yet; failed runs (`opportunity_runs`) are not exposed at all.
- CIO `suggested_allocation_pct` and INVEST are advice-shaped, and allocation ignores a PASS verdict (`cio.py:52-66`). Remove or reframe.

## Phase 14: Evals and model routing
- [DONE 3b.6: circuit breaker counts every transient error within a window; the retry is skipped once the breaker is open] First end-to-end run (3b.5): the primary `nvidia:moonshotai/kimi-k3.1-pro` failed 3 times in a row (transient) and was then rate limited within two minutes; 6 of 7 personas were served by the fallback `nemotron-3.5-super-vl-120b-a12b`. Measure primary reliability and latency before keeping it first in the chain.
- [DONE 3b.6] `GET /api/v1/llm/status` shows the stored per-model `status` (for example `cooldown`) after its `until` has passed, because `routers/llm.py` does not compare `until` with the current time. Routing and `mode` do compare it, so only the display is stale. Report `ok` (or an `expired` flag) once `until` is past.

## Phase 15: Observability and hardening
Gateway race findings from the 3b.6 rerun (GOOG, 4 December 2026):
- A success clears a cooldown that was set while the call was running. `mark_ok` resets the model's state unconditionally. In the GOOG run, buffett's kimi call had started before kimi's 429 cooldown was set; its success at 19:57:21 cleared that cooldown about 24 s early, so dalio tried kimi again (a transient error, then a 429). A success should only clear state written before its call started.
- Model state is checked before waiting for a call slot (`LLM_MAX_CONCURRENCY`, up to `LLM_LIMITER_MAX_WAIT_SECONDS`, 60 s) and not re-checked after. A call can therefore use a model that went into cooldown while it waited. Re-check the state once the slot is acquired.
- kimi (`nvidia:moonshotai/kimi-k3.1-pro`) returns 429s at about 8 requests per minute, well below the 40 rpm recorded in `MODEL_CATALOG`. Check NVIDIA's docs for its real limit (per model, per account, or token-based) and set it in the catalog.

## Cleanup (any quiet moment)
- [DONE 3b.6: `backend/.dockerignore`] No `.dockerignore` in `backend/`: the build context was about 475 MB (likely `backend/.venv`), and `COPY . .` puts it in every image.
- The Celery worker runs as root (Celery's security warning at startup); `celery_beat` does not stop within compose's 10 s and is killed (exit 137).
- Log lines use an em dash, which a Windows `cmd` console shows as mojibake when reading `docker compose logs`.
- Unused imports: routers/pipeline.py (3), tasks/ingest_news.py (2); f-strings without placeholders in routers/demo.py.
- 8 mypy errors in app/ (yfinance_connector.py, fmp.py, pipeline.py, demo.py, wrapper.py).
- Deprecated pydantic `json_encoders` in `schemas/financial.py:23`.
- `raise` inside `except` without `from` (`analyse_opportunity.py:198`, `ingest_macro.py:57`); `d != d` NaN check in `yfinance_connector.py:27`; four unneeded `# noqa: BLE001`.
- Remove ruff per-file ignores as files get cleaned. [DONE] Pin the TimescaleDB image tag in CI (2.26.1-pg16). Add a path filter so frontend-only pushes skip backend CI.

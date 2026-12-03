# Phase 2 prompts: Tests and CI

Goal: a safety net before any more changes. The tests record what the code does today. They do not change behavior.

Suggested location in the repo: `docs/phases/phase-02-prompts.md`

## How to run

1. `git checkout main && git pull && git checkout -b phase-2-tests-ci`
2. Run the prompts in order, one fresh Cursor chat each (Opus 5.5 High).
3. After each: read the report, run `cd backend; pytest -q`, commit.
4. Push the branch after 2.1 so GitHub Actions runs. Paste me the reports from 2.1 and 2.3 (CI and database tests are where surprises happen).
5. Merge when 2.5 is done.

---

## Prompt 2.1: Test tooling and CI

```text
Read AGENTS.md first. Phase 2, prompt 2.1 of 5: test tooling and CI. Windows machine: use PowerShell and ripgrep. If the code differs from this description, stop and ask. Do not edit any source file under backend/app in this prompt.

1. Create backend/requirements-dev.txt with pytest, pytest-asyncio, pytest-cov, fakeredis, ruff and mypy. Install them, then pin the exact installed versions.
2. Create backend/pyproject.toml with: pytest config (testpaths = tests, asyncio_mode = auto, a marker `db` described as "needs a Postgres/Timescale database"); ruff config; a lenient mypy config (ignore_missing_imports, not strict).
3. For ruff, choose the strictest rule set that passes today with ZERO source edits (start from E and F). List what you excluded in the report.
4. Create backend/tests/__init__.py-free layout: backend/tests/conftest.py with an autouse fixture that (a) sets DATABASE_URL to a dummy value with monkeypatch unless TEST_DATABASE_URL is set, and (b) clears the get_settings() lru_cache before and after each test.
5. Create backend/tests/unit/test_smoke.py: one test that imports app.core.config and asserts the default watchlist has 20 entries.
6. Create .github/workflows/backend-ci.yml: runs on push and pull_request; Python version taken from backend/Dockerfile; installs requirements.txt and requirements-dev.txt with pip caching; runs `ruff check`, then `pytest -m "not db"`; runs mypy as a non-blocking step (continue-on-error).
7. Add .pytest_cache, .ruff_cache, .mypy_cache, .coverage and htmlcov to .gitignore.
8. AGENTS.md: replace "Tests: none exist yet" with the real commands (run tests, run lint).

Constraints: no real tests beyond the smoke test; no network; nothing under frontend/.
Acceptance: `cd backend; pytest -q` passes; `ruff check .` passes; the workflow YAML is valid.
Report: files changed, commands and results, rules you excluded from ruff, anything noticed but not touched.
```

---

## Prompt 2.2: Tests for the pure logic (no database)

```text
Read AGENTS.md first. Phase 2, prompt 2.2 of 5: characterization tests for pure logic. Windows machine. Do NOT modify any source file under backend/app. If you think behavior is wrong, still test the current behavior, add a `# NOTE:` comment, and list it in the report.

Modules (read each one and its callers first; the code wins over this description): signals/scorer.py, signals/quality_gate.py, agents/partitioner.py, analysis/committee.py, analysis/variance.py, analysis/asymmetric.py, analysis/cio.py.

Write tests under backend/tests/unit/ (mirror the app folders). For every public function cover: a normal case, empty or None input, boundaries exactly at thresholds, and ties. Also cover these behaviors (verify each in the code first):
- scorer: weights come from settings and the composite score matches a hand calculation; the quality gate passes or blocks around its threshold.
- partitioner: each persona receives only its allowed data types and nothing else.
- committee: regime weighting is applied; consensus becomes WAIT when two or more personas say WAIT; dissent is reported.
- variance: rounds below the confidence standard-deviation threshold are flagged.
- asymmetric: flag requires at least 3 BUY votes and average conviction of at least 70.
- cio: allocation tiers (>=80 -> 8, >=65 -> 5, >=50 -> 3, >=35 -> 1.5, else 0), the 1.5x asymmetric multiplier capped at 10, and the final verdict mapping (INVEST, MONITOR, PASS, WAIT).

Put every assertion that depends on the set of 7 personas in one file, tests/unit/analysis/test_committee_persona_set.py, because Phase 4 changes the set. Build test inputs with small helper functions in backend/tests/factories.py.

Constraints: deterministic, no network, no database, no real LLM calls.
Acceptance: `cd backend; pytest -q` passes. Run `pytest --cov=app/signals --cov=app/analysis --cov=app/agents --cov-report=term-missing` once and include the percentages for these modules in the report.
Report: files created, coverage numbers, behaviors that look wrong (with file and line), anything noticed but not touched.
```

---

## Prompt 2.3: Detector tests against a real database

```text
Read AGENTS.md first. Phase 2, prompt 2.3 of 5: tests for the five signal detectors (backend/app/signals/detectors: volume_spike, price_breakout, insider_cluster, news_catalyst, sector_momentum). Windows machine. Do NOT modify any file under backend/app. Never open or print .env.

Why a real database: the detectors query Postgres/Timescale tables.

1. Add DB fixtures to backend/tests/conftest.py (or tests/db/conftest.py): connect with TEST_DATABASE_URL; if it is not set, SKIP db tests (do not fail). Create or use a separate database named hedgefund_test; apply the Alembic migrations once per test session; truncate the tables between tests. Mark all such tests with @pytest.mark.db and put them in backend/tests/db/detectors/.
2. For each detector, follow its existing call pattern (sync or async) and write cases for: triggers, does not trigger, not enough history, values exactly at the threshold, and ignoring other tickers' rows. Use the default thresholds from settings. For news_catalyst, also test keyword matching and case-insensitivity.
3. Update .github/workflows/backend-ci.yml: add a timescaledb service (same image as docker-compose.yml), set TEST_DATABASE_URL, and make the pytest step run ALL tests including db ones.
4. AGENTS.md testing section: add the 3 commands to run db tests locally (start the timescaledb service, create hedgefund_test, set TEST_DATABASE_URL). Use a placeholder password, never a real one.

Constraints: deterministic (explicit timestamps, no real clock dependence); no network.
Acceptance: with the local database up, `cd backend; pytest -q` passes including db tests; without TEST_DATABASE_URL, db tests are skipped and the rest pass.
Report: files created, commands you ran and results, detector behaviors that look wrong (file and line), anything noticed but not touched.
```

---

## Prompt 2.4: Tests for settings, model catalog, spend tracker and the LLM wrapper

```text
Read AGENTS.md first. Phase 2, prompt 2.4 of 5: tests for configuration and the LLM boundary. Windows machine. Do NOT modify any file under backend/app. If current behavior looks wrong, test it as is, add a `# NOTE:` comment, and list it in the report.

Write tests under backend/tests/unit/ for:
- app/core/config.py: defaults; parsing helpers (watchlist, news keywords, sector map, signal weights, fallback model list); api_key_for (empty key gives None, unknown provider raises ValueError); an invalid agent_provider is rejected; missing DATABASE_URL raises; secrets are not shown when the settings are printed.
- app/core/llm_config.py: every model in the default chain exists in the catalog; free models cost 0; retired models are flagged; default_params are set for the models that have them.
- app/llm/spend_tracker.py: cost calculation for two catalog models checked by hand; an unpriced model returns 0.0 with a warning (comment that Phase 3a fixes this); the daily cap logic using fakeredis (spend accumulates, a call over the cap is blocked, the cap value comes from settings).
- app/llm/wrapper.py using a fake OpenAI client: provider config and key selection; the model's default_params are merged into the request; the client is created with max_retries=0; a missing key raises a clear error; spend is recorded after a call; an exceeded budget blocks the call.
- app/core/redis_client.py: the client is built with the expected timeouts (inspect the connection kwargs).

Constraints: no network, no real LLM, no real Redis, deterministic.
Acceptance: `cd backend; pytest -q` passes.
Report: files created, behaviors that look wrong (file and line), anything noticed but not touched.
```

---

## Prompt 2.5: Docs cleanup and Phase 2 wrap-up

```text
Read AGENTS.md first. Phase 2, prompt 2.5 of 5 (last): documentation fixes only. Windows machine. Do not change any code except one docstring named below.

1. AGENTS.md section 2 item 3: the real stack is Vite + React, with the NVIDIA, Google and Groq model chain (not "DeepSeek/OpenRouter"), yfinance, and 7 personas moving to 4.
2. PROJECT_CONTEXT.md section 12: rewrite subsections 12.2, 12.4 and 12.5 so they match the current design: one free provider chain for every role; paid tiers are an optional, currently unused future lane; modes are quota-based (NORMAL, DEGRADED, CACHE_ONLY); remove statements that describe a paid standard tier or OpenRouter as the free lane. Keep the facts about free-tier terms and limits.
3. PROJECT_CONTEXT.md section 11.1: describe the real test layout (tests/unit, tests/db, factories, fixtures, markers, CI).
4. PROJECT_CONTEXT.md section 13: mark Phase 2 as done.
5. backend/app/llm/wrapper.py: update only the module docstring so it lists the real providers (NVIDIA, Google, Groq, DeepSeek, OpenRouter) and the real default model. No code changes.

Constraints: minimal edits; no rewrites of unrelated sections.
Acceptance: `cd backend; pytest -q` and `ruff check .` still pass.
Report: files changed, anything noticed but not touched.
```

---

## Phase 2 done checklist

- [ ] CI is green on GitHub for the branch
- [ ] `pytest -q` passes locally, with and without the database
- [ ] Coverage report saved in the 2.2 report
- [ ] Docs updated; branch merged into main

Next: Phase 3a (LLM gateway).

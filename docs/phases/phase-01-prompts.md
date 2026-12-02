# Phase 1 prompts: Repo hygiene and configuration

Goal of the phase: one place for configuration, a tidy repo, no behavior change (except the intentional daily spend cap change in prompt 1.3).

Suggested location in the repo: `docs/phases/phase-01-prompts.md`

## How to run this phase

1. Make sure your working tree is clean, then create the branch yourself:

   `git checkout main && git pull && git checkout -b phase-1-hygiene-config`
2. Run the prompts **in order**, one per Cursor chat. Start a fresh chat for each prompt.
3. After each prompt: read Cursor's final report, run the "Check afterwards" steps, and commit (`git add -A && git commit -m "phase 1.X: ..."`).
4. If a report says something surprising, or Cursor stopped to ask a question, paste it to me before running the next prompt. I may need to adjust the next one.
5. When all four are done, merge the branch into main.

Every prompt ends with the same reporting rule so the answers are comparable.

---

## Prompt 1.1: Housekeeping (file moves only, no code changes)

```text
You are working on the HedgeFund AI repo. Before doing anything, read AGENTS.md and PROJECT_CONTEXT.md in the repo root (especially AGENTS.md section 3 and PROJECT_CONTEXT.md section 13, Phase 1).

This is Phase 1, prompt 1.1 of 4. Scope: repository housekeeping ONLY. Do not edit any Python, TypeScript, or Docker file. If anything below does not match what you find, stop and ask me instead of guessing.

Tasks:
1. Move HEDGEFUND_AI_PROJECT_GUIDE.md from the repo root into docs/ using `git mv` (target: docs/HEDGEFUND_AI_PROJECT_GUIDE.md).
2. The repo root contains a stray package-lock.json. First confirm there is NO package.json in the repo root and that the file is essentially empty (it should contain an empty "packages" object). If both are true, remove it with `git rm`. If not, stop and tell me what you found.
3. Move the folder frontend/broll/ (marketing video HTML assets, not part of the app) to docs/assets/broll/ using `git mv`. Before moving, search frontend/src, frontend/index.html, frontend/vite.config.*, frontend/package.json and docker-compose.yml for any reference to "broll". If anything references it, stop and report instead of moving.
4. Update path references only where they are now wrong:
   - AGENTS.md: the repo map entry for HEDGEFUND_AI_PROJECT_GUIDE.md should say it lives in docs/.
   - PROJECT_CONTEXT.md: any mention of the guide living in the repo root.
   Make minimal edits. Do not rewrite or reformat these files.
5. Verify .env is not tracked: run `git check-ignore -v .env` and `git ls-files | grep -x ".env"`. Report both results. Do NOT open, print, or modify the .env file.

Constraints:
- No source code changes. No renames beyond the moves above. Do not touch frontend/src.

Acceptance:
- `git status` shows only: the guide move, the package-lock.json deletion, the broll move, and small edits to AGENTS.md / PROJECT_CONTEXT.md.
- `docker compose config` still validates (if Docker is available).

Final report format: (1) files changed, (2) commands you ran and their results, (3) anything you noticed but did not touch.
```

Check afterwards: `git status` looks like the list above; open `docs/` and confirm the guide, `archive/`, and `assets/broll/` are there.

---

## Prompt 1.2: Create the central settings module and `.env.example` (additive only)

```text
You are working on the HedgeFund AI repo. Read AGENTS.md and PROJECT_CONTEXT.md first (AGENTS.md section 3, PROJECT_CONTEXT.md sections 7.3, 12 and 13 Phase 1).

This is Phase 1, prompt 1.2 of 4. Scope: ADD a central settings module and a .env.example. Do NOT change any existing call site in this prompt (that is prompt 1.3). If the code differs from what is described here, the code wins: report the difference.

Context (from a review of the repo; verify each item against the code):
- Configuration is currently read with os.environ.get(...) at import time in ~30 places under backend/app.
- The WATCHLIST variable is read in six files with the same parsing (split on commas, strip, drop empties, NO case change): tasks/ingest_price.py, ingest_news.py, ingest_fundamentals.py, ingest_insider.py, backfill_history.py, scan_market.py. Five use a _DEFAULT_WATCHLIST constant; scan_market.py has a literal default.
- There is no backend/app/core package yet.

Tasks:
1. Inventory first. Run `grep -rnE "os\.environ|os\.getenv" backend/app` and list every variable with its default and file. Include this table in your final report.
2. Compare the six WATCHLIST defaults. If they are not all identical, stop and report the differences before continuing.
3. Add `pydantic-settings>=2.2` to backend/requirements.txt (keep the existing pydantic>=2.0 line).
4. Create backend/app/core/__init__.py (empty) and backend/app/core/config.py containing:
   - `class Settings(BaseSettings)` with flat fields that use EXACTLY the same environment variable names and the SAME defaults as the code has today. Expected fields (confirm each against the code; the code wins):
     DATABASE_URL (required, no default), REDIS_URL ("redis://redis:6379/0"), WATCHLIST (the current 20-ticker default string), SCAN_INTERVAL_SECONDS (900), SIGNAL_QUALITY_GATE (0.35), WEIGHT_VOLUME_SPIKE (0.25), WEIGHT_PRICE_BREAKOUT (0.25), WEIGHT_INSIDER_CLUSTER (0.20), WEIGHT_NEWS_CATALYST (0.20), WEIGHT_SECTOR_MOMENTUM (0.10), OPPORTUNITY_DEDUP_TTL_SECONDS (3600), MIN_INSIDER_CLUSTER_SIZE (2), INSIDER_CLUSTER_WINDOW_DAYS (30), VOLUME_ZSCORE_THRESHOLD (2.0), GAP_THRESHOLD (0.03), SECTOR_MAP ("{}", a JSON string), SECTOR_MOMENTUM_THRESHOLD (0.02), SECTOR_MIN_COVERAGE (0.6), NEWS_CATALYST_KEYWORDS ("earnings,surprise,partnership,acquisition,FDA,approval,revenue,upgrade"), AGENT_VARIANCE_THRESHOLD (8.0), AGENT_PROVIDER ("openrouter", allowed: "deepseek" or "openrouter"), AGENT_MODEL ("nvidia/nemotron-3-super-120b-a12b:free"), DEEPSEEK_API_KEY, OPENROUTER_API_KEY, MASSIVE_API_KEY, FMP_API_KEY (all four optional, default None), POSTGRES_PASSWORD (optional, used by docker-compose).
   - Field names in Python are lower_snake_case (for example `scan_interval_seconds`); pydantic-settings maps them case-insensitively to the env var names. Set `extra="ignore"`. Do not require a .env file to exist (Docker injects the environment).
   - Computed read-only properties that preserve today's parsing exactly: `watchlist` (list[str]: split on commas, strip, drop empties, NO case change), `news_catalyst_keywords` (list[str], same parsing as news_catalyst.py today), `sector_map` (dict via json.loads), `signal_weights` (dict with keys volume_spike, price_breakout, insider_cluster, news_catalyst, sector_momentum), and a method `api_key_for(provider: str) -> str | None`.
   - `get_settings()` decorated with `functools.lru_cache`. Importing app.core.config must not read or validate the environment; only calling get_settings() does.
   - app/core/config.py must not import anything else from the app package (avoid circular imports).
5. Create .env.example at the repo root. Group variables with short comments. Secrets and keys are blank placeholders. Never use real values. Derive the DATABASE_URL example from docker-compose.yml (service name, user, database) and from how backend/app/db/engine.py consumes it. DO NOT open, print, or copy anything from the real .env file.

Constraints:
- Do not modify any file other than: backend/requirements.txt, the new files under backend/app/core/, and .env.example.
- Do not change any existing os.environ call. Do not add tests (tests arrive in Phase 2).

Acceptance:
- With only DATABASE_URL set to a dummy value, this works from the backend folder: `python -c "from app.core.config import get_settings; s=get_settings(); print(len(s.watchlist), s.scan_interval_seconds, s.signal_weights)"`.
- Every default matches the original literal (include a before/after defaults table in your report).

Final report format: (1) files changed, (2) the inventory table and the defaults comparison, (3) commands you ran and results, (4) anything you noticed but did not touch.
```

Check afterwards: skim `config.py` (field names match env names, no logic beyond parsing); confirm `.env.example` has no real secrets.

---

## Prompt 1.3: Migrate every call site to the settings module, and set the new spend caps

```text
You are working on the HedgeFund AI repo. Read AGENTS.md and PROJECT_CONTEXT.md first (AGENTS.md section 3; PROJECT_CONTEXT.md sections 5.8, 12 and 13 Phase 1).

This is Phase 1, prompt 1.3 of 4. Prompt 1.2 created backend/app/core/config.py (Settings and get_settings()). Scope: replace every direct environment read in backend/app with the settings module, and remove the duplicated watchlist defaults. Behavior must stay the same, except for the intentional spend cap change in step 6. If anything does not match this description, stop and ask.

Tasks:
1. Replace environment reads with get_settings() in these files (verify the list with `grep -rnE "os\.environ|os\.getenv" backend/app`):
   - app/main.py (the API key presence check)
   - app/db/engine.py (DATABASE_URL)
   - app/tasks/celery_app.py (REDIS_URL, SCAN_INTERVAL)
   - app/tasks/ingest_price.py, ingest_news.py, ingest_fundamentals.py, ingest_insider.py, backfill_history.py, scan_market.py (WATCHLIST)
   - app/tasks/ingest_macro.py, app/tasks/analyse_opportunity.py (REDIS_URL, AGENT_PROVIDER, AGENT_MODEL)
   - app/routers/demo.py, events.py, pipeline.py (REDIS_URL)
   - app/signals/queue.py (REDIS_URL, OPPORTUNITY_DEDUP_TTL_SECONDS)
   - app/signals/scorer.py, quality_gate.py (weights, gate threshold)
   - app/signals/detectors/insider_cluster.py, volume_spike.py, price_breakout.py, sector_momentum.py, news_catalyst.py
   - app/analysis/variance.py (AGENT_VARIANCE_THRESHOLD)
   - app/llm/wrapper.py (DEFAULT_MODEL, DEFAULT_PROVIDER, and the API key lookup, which should use settings.api_key_for(provider))
   - app/connectors/massive.py and fmp.py (API keys; if the key is missing, raise a clear error with the variable name, at construction time like today)
2. Keep existing module-level constant names (for example QUALITY_GATE_THRESHOLD, DEFAULT_MODEL, DEFAULT_PROVIDER, VOLUME_ZSCORE_THRESHOLD, NEWS_CATALYST_KEYWORDS) because other modules import them. Assign them from settings so imports elsewhere do not break.
3. Watchlist: all six task files must use settings.watchlist. Delete every `_DEFAULT_WATCHLIST` constant and the literal default in scan_market.py. There must be exactly one definition of the default watchlist in the codebase (in config.py).
4. In news_catalyst.py only swap where the keyword list comes from. Do NOT change the f-string SQL construction (it is fixed in Phase 3).
5. Preserve error behavior and import-time semantics as closely as possible (for example DATABASE_URL was required at import in db/engine.py; keep that effect by calling get_settings() there).
6. Spend caps (intentional behavior change):
   - Add to Settings: LLM_DAILY_CAP_USD (default 1.00) and LLM_MONTHLY_CAP_USD (default 18.00).
   - In app/llm/spend_tracker.py replace the hardcoded DEFAULT_DAILY_LIMIT_USD = 10.0 so the default daily limit comes from settings.llm_daily_cap_usd. Keep the constant name if other code imports it.
   - The monthly cap is only DEFINED now. Do not implement monthly enforcement (that is Phase 3). Add a short comment saying so.
   - Add both variables to .env.example with a comment.
7. Do not rename any environment variable. Do not change docker-compose.yml.

Constraints:
- No logic changes beyond the above. No new features. No changes under frontend/.
- If a change would alter behavior in a way not described here, stop and ask.

Acceptance:
- `grep -rnE "os\.environ|os\.getenv" backend/app` returns hits ONLY in backend/app/core/config.py (and none elsewhere).
- `grep -rn "_DEFAULT_WATCHLIST" backend/app` returns nothing.
- `python -m compileall backend/app` succeeds.
- If Docker is available: `docker compose up --build` starts all services, the api container becomes healthy, and startup logs still show the routing table and API-key checks.

Final report format: (1) files changed, (2) a before/after list of each replaced variable, (3) commands you ran and results, (4) anything you noticed but did not touch.
```

Check afterwards: run `docker compose up --build`; confirm api is healthy and the startup logs look as before. **Note:** the daily cap default drops from $10 to $1. With a free model that costs nothing; if you switch to a paid model and runs stop, raise `LLM_DAILY_CAP_USD` in your `.env`.

---

## Prompt 1.4: LLM settings structure, model catalog, docstring fixes, docs sync

```text
You are working on the HedgeFund AI repo. Read AGENTS.md and PROJECT_CONTEXT.md first (especially PROJECT_CONTEXT.md section 12 "Model strategy and free-tier fallback" and section 13 Phase 1).

This is Phase 1, prompt 1.4 of 4 (the last). Prompts 1.2 and 1.3 created and adopted backend/app/core/config.py. Scope: (A) define the LLM settings structure and move the model price table into data, (B) make stale persona-count docstrings count-neutral, (C) sync the docs. This prompt must not add fallback or routing logic. If anything differs from this description, stop and ask.

Part A: LLM settings structure and model catalog
1. Create backend/app/core/llm_config.py with plain typed models (pydantic or dataclasses):
   - ModelPrice: input_cache_hit, input_cache_miss, output (all USD per 1M tokens, floats). Optional extra fields for peak pricing may exist but default to None.
   - ModelSpec: id, provider ("deepseek" or "openrouter"), tier ("premium", "standard" or "free"), price (ModelPrice or None), supports_tool_calling (bool or None), supports_json_mode (bool or None), context_window (int or None), data_use ("may_train", "no_training" or "unknown").
   - A MODEL_CATALOG data table keyed by model id.
2. Look at the existing pricing table and any free-model entries in backend/app/llm/spend_tracker.py. Move those entries into MODEL_CATALOG as DATA. Preserve the numeric prices exactly. For every capability or data-use fact you cannot verify from the code, use None or "unknown". Do NOT invent capability facts.
3. Update spend_tracker.py to read prices from the catalog through a small accessor. Public function names, signatures, and cost results must stay identical, and a model missing from the catalog must still return $0.00 with a warning (that bug is fixed in Phase 3; do not fix it now).
4. Add optional fields to Settings (app/core/config.py): LLM_FALLBACK_MODELS (comma-separated "provider:model" entries, default empty), LLM_MODEL_PERSONA, LLM_MODEL_EXTRACTOR, LLM_MODEL_EXPLAINER, LLM_MODEL_SUMMARIZER (each an optional "provider:model" string, default None). Add parsing helpers (for example `fallback_models` returning a list of (provider, model) tuples). Nothing may consume these yet. Add a clear comment that they are consumed from Phase 3 onward.
5. Add the new variables to .env.example (commented out, with a one-line explanation each).

Part B: docstring and comment fixes (comments and docstrings ONLY, no code changes)
Persona counts are changing in Phase 4, so make these count-neutral (for example "all persona verdicts", "the configured personas"):
- app/agents/schemas.py ("all seven persona agents")
- app/tasks/analyse_opportunity.py (the docstrings mentioning "seven persona names", "the 7 personas: ...", and "all five agent verdicts")
- app/routers/opportunities.py ("All five agent verdicts", "all 5 personas")
- app/analysis/committee.py (module docstring and the two function docstrings that say "seven")
- app/analysis/variance.py (module docstring and function docstrings that say "seven")
- app/analysis/asymmetric.py ("all five agent verdicts", "the five personas")
Do NOT change the phrase "five signal detectors" in app/tasks/scan_market.py (that count is correct). Leave numeric thresholds and logic alone.

Part C: docs sync (minimal factual edits only)
- AGENTS.md: update the environment variable list to include the new variables (LLM_DAILY_CAP_USD, LLM_MONTHLY_CAP_USD, LLM_FALLBACK_MODELS, LLM_MODEL_*) and mention that app/core/config.py is the only place that reads configuration.
- PROJECT_CONTEXT.md: in section 5.8, mark the duplicated-watchlist issue (item 2) as fixed in Phase 1; in section 5.3 note that prices now live in app/core/llm_config.py; in section 5.2 or 5.7 add app/core to the tech stack or layout mention if appropriate.
Make small edits and show me the diff summary. Do not rewrite sections.

Constraints:
- No behavior changes. No fallback logic. No new endpoints. Nothing under frontend/.

Acceptance:
- `python -m compileall backend/app` succeeds.
- `grep -rnE "os\.environ|os\.getenv" backend/app` still returns hits only in app/core/config.py.
- `grep -rniE "seven|five (agent|persona)|all 5 persona|7 persona" backend/app` shows no stale persona-count text in docstrings (list anything left and why).
- If Docker is available: `docker compose up --build` starts healthy.

Final report format: (1) files changed, (2) the catalog entries you created and where each came from, (3) commands you ran and results, (4) anything you noticed but did not touch.
```

Check afterwards: skim `llm_config.py` (no invented capability claims), run `docker compose up --build`, and confirm the api is healthy.

---

## Phase 1 done checklist

- [ ] `grep -rnE "os\.environ|os\.getenv" backend/app` shows only `app/core/config.py`
- [ ] Only one default watchlist exists, in `config.py`
- [ ] `docker compose up --build` is healthy and the pipeline still runs
- [ ] `.env.example` exists with no real secrets; `.env` is git-ignored
- [ ] Docs updated; branch merged into main

Next up: Phase 2 (tests and CI). Tell me when Phase 1 is merged.

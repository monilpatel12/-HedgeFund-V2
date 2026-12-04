# Phase 3a prompts: LLM gateway

Goal: the app survives provider outages, rate limits, and retired models by moving down the model chain automatically, and it never overspends or overruns free quotas.

Suggested location in the repo: `docs/phases/phase-03a-prompts.md`

## How to run

1. `git checkout main && git pull && git checkout -b phase-3a-llm-gateway`
2. Run the prompts in order, one fresh Cursor chat each (Opus 5.5 High). Commit after each one.
3. Paste me the reports from 3a.2 and 3a.3 (the failover and limiter logic is where mistakes hide).
4. Do not restart the worker and beat containers yet. Phase 3b makes the pipeline itself robust, then we run it for real.

---

## Prompt 3a.1: Call hygiene and error classification

```text
Read AGENTS.md first. Phase 3a, prompt 1 of 5: LLM call hygiene and error classification. Windows machine. Scope: backend/app/llm and its tests only. If the code differs from this description, stop and ask.

1. In llm/exceptions.py add an enum `LLMErrorKind`: RATE_LIMIT, TRANSIENT (5xx, timeout, connection), MODEL_GONE (404, 410, or 400 saying the model is unknown), AUTH (401, 403), BAD_REQUEST (other 4xx, for example request too large), BAD_OUTPUT (empty or unparsable content), CONFIG (missing API key). Give LLMCallError a `kind` field and an optional `retry_after_seconds` (from the Retry-After header on 429 and 503 when present).
2. Add `classify_exception(exc) -> LLMCallError` mapping the OpenAI SDK exceptions (RateLimitError, APITimeoutError, APIConnectionError, AuthenticationError, PermissionDeniedError, NotFoundError, BadRequestError, other APIStatusError by status code). Unit-test every mapping.
3. Add setting `llm_call_timeout_seconds` (default 60) and pass it as the request timeout on every call.
4. Merge the duplicated request logic of llm_call and llm_call_with_persona_parsed into one private `_complete(...)` (budget pre-check, client call, usage, cost, content extraction). Both public functions use it. Their signatures and return types stay the same.
5. Inside `_complete`: a missing API key raises kind=CONFIG with its own message (not "API error"); an empty `choices` list raises kind=BAD_OUTPUT instead of IndexError; deep-copy default_params per call and never let them override model, messages, max_tokens or timeout.
6. Keep creating one AsyncOpenAI client per call (Celery tasks use asyncio.run, so a shared client is unsafe), but always close it in a finally block.
7. Delete the unused `llm_call_with_persona` and its tests.
8. Update the Phase 2 tests that pinned the old behavior (missing-key message, IndexError, shallow copy).

Constraints: no failover, cooldowns or limiter yet. Nothing under frontend/. No network in tests.
Acceptance: `cd backend; pytest -q` and `ruff check .` pass.
Report: files changed, test results, anything noticed but not touched.
```

---

## Prompt 3a.2: Ordered chain, failover, cooldowns

```text
Read AGENTS.md first. Phase 3a, prompt 2 of 5: ordered chain with failover and cooldowns. Windows machine. Scope: new backend/app/llm/gateway.py plus small call-site changes. If the code differs from this description, stop and ask.

Prompt 3a.1 added LLMErrorKind and `_complete` in llm/wrapper.py.

1. `resolve_chain(role="persona") -> list[tuple[provider, model]]`: the role override from settings (model_for_role) if set, else (agent_provider, agent_model); then settings.fallback_models; de-duplicated. Skip, with a WARNING (once per process), entries whose model is not in MODEL_CATALOG or whose provider has no API key.
2. Per-model state in Redis, key `llm:state:{provider}:{model}`: status (ok, cooldown, unavailable), until (epoch seconds), consecutive_failures, last_error_kind, updated_at. Use the helper in app/core/redis_client.py. Small functions: get_state, mark_cooldown, mark_unavailable, mark_ok.
3. `async def complete(redis_client, messages, system, role="persona", validate=None, max_tokens=...)`. On EVERY call walk the chain from the top (a recovered primary is used again as soon as its cooldown ends), skipping models whose state is cooldown or unavailable and not yet expired. For each model call `_complete` and handle the outcome:
   - RATE_LIMIT: cooldown = retry_after_seconds if given, else 60s; fail over immediately.
   - TRANSIENT: one retry on the same model after a short backoff (1s plus jitter); if it fails again, count a consecutive failure and fail over. After 3 consecutive failures open a 120s cooldown.
   - MODEL_GONE: mark unavailable for 6 hours; fail over immediately; log ERROR naming the model.
   - AUTH, CONFIG: mark unavailable for 24 hours; log ERROR; fail over.
   - BAD_REQUEST: do not mark the model; fail over for this call only.
   - BAD_OUTPUT, or `validate(content)` raising or returning False: no cooldown; try the next model.
   - Success: mark_ok and return the result dict plus `attempts` (model, outcome, latency) and the `model` actually used.
   If every model fails or is skipped, raise `AllModelsUnavailableError` (new, in exceptions.py) carrying the attempts and the earliest cooldown expiry.
4. Route llm_call and llm_call_with_persona_parsed through `complete`; for the parsed one pass a `validate` that checks the JSON against AgentVerdict. Signatures and the AgentVerdict return stay the same. Budget checks stay where they are.
5. In tasks/analyse_opportunity.py, the persona task retries only on AllModelsUnavailableError, with countdown = seconds until the earliest cooldown expiry (minimum 15, maximum 120). Every other LLMCallError kind fails the task without retry.
6. Settings (core/config.py and .env.example): llm_cooldown_default_seconds=60, llm_breaker_failures=3, llm_breaker_open_seconds=120, llm_unavailable_hours=6.

Tests (fakeredis plus a scripted fake client): a recovered top model is used again after its cooldown; 429 with Retry-After; 503 retried once then failover; 410 marks unavailable for 6h and is skipped on the next call; auth error; all models failing raises AllModelsUnavailableError; a validate failure moves to the next model; state persists across calls.
Constraints: no rate limiter yet (3a.3). Nothing under frontend/.
Acceptance: `cd backend; pytest -q` and `ruff check .` pass.
Report: files changed, test results, anything noticed but not touched.
```

---

## Prompt 3a.3: Rate limiter and concurrency cap

```text
Read AGENTS.md first. Phase 3a, prompt 3 of 5: client-side rate limiting and a concurrency cap. Windows machine. Scope: new backend/app/llm/limiter.py plus gateway integration. If the code differs from this description, stop and ask.

Facts: ModelSpec.rate_limits (rpm, rpd, tpm, tpd) is filled in app/core/llm_config.py. NVIDIA's 40 requests per minute may apply to the whole account.

1. In llm_config.py add PROVIDER_RATE_LIMITS: dict[str, RateLimits] with nvidia rpm=40 (shared by all NVIDIA models). Other providers empty.
2. limiter.py: Redis sliding-window counters shared by all workers for requests per minute, tokens per minute, requests per day and tokens per day (rolling 24h), per model and per provider. API: `async try_acquire(redis, provider, model, est_tokens, now=None)` returns ok or `wait_seconds` until the soonest window frees; `async record_usage(redis, provider, model, tokens, now=None)` after the call with the real token count. est_tokens = prompt characters / 4 + max_tokens, used only for models that have a tpm or tpd limit.
3. Gateway: call try_acquire before each model; if refused, skip to the next model without blocking. If every model was skipped only because of limits, wait for the shortest wait_seconds (up to llm_limiter_max_wait_seconds) and walk the chain once more; if still blocked raise AllModelsUnavailableError with the earliest expiry.
4. Global concurrency cap: a Redis-backed semaphore with setting llm_max_concurrency (default 4), held around each model call. Use leases with an expiry so a crashed worker cannot hold a slot forever.
5. A 429 from the provider still triggers the normal cooldown from 3a.2. The limiter is an optimization, not the source of truth.
6. Settings (core/config.py and .env.example): llm_limiter_max_wait_seconds=60, llm_max_concurrency=4.

Tests (fakeredis, explicit timestamps through the `now` argument): rpm and tpm windows slide correctly; the NVIDIA provider-wide limit is shared across its three models; the chain skips a limited model and uses the next; it waits and proceeds when all are limited; a semaphore lease expires; concurrency never exceeds the cap with 10 parallel callers.
Constraints: nothing under frontend/.
Acceptance: `cd backend; pytest -q` and `ruff check .` pass.
Report: files changed, test results, anything noticed but not touched.
```

---

## Prompt 3a.4: Spend safety, monthly cap, modes, status endpoint

```text
Read AGENTS.md first. Phase 3a, prompt 4 of 5: spend safety, monthly cap, modes, status endpoint. Windows machine. If the code differs from this description, stop and ask.

1. Fail closed on unpriced models: a model with no catalog entry is skipped by the gateway (log ERROR), and calculate_call_cost raises UnknownModelError instead of silently returning 0.0. Free models are explicit catalog entries with price 0.0, so they keep working.
2. Replace the fixed $0.005 pre-flight estimate with a token-based estimate from the catalog price (0 for free models). Make check-and-reserve atomic: reserve the estimate in Redis (INCRBYFLOAT) before the call and settle to the actual cost after, so parallel calls cannot jointly overshoot.
3. Enforce llm_monthly_cap_usd: monthly spend in Redis (key per YYYY-MM, 40-day expiry). A paid model is skipped when the daily or monthly cap would be exceeded; free models are unaffected.
4. Modes: `async get_llm_mode(redis) -> LLMMode` with NORMAL (the first chain model is available), DEGRADED (it is unavailable or cooling down but another model is available), CACHE_ONLY (no model available), plus a `degraded_reason` string such as "primary cooling down until 14:05 UTC (rate_limit)".
5. New endpoint GET /api/v1/llm/status returning the mode, degraded_reason, and for each chain entry: provider, model, status, until, consecutive_failures, last_error_kind, and today's request and token usage versus its limits. No secrets.

Tests: unpriced model blocked; reservation prevents overshoot with parallel calls; the monthly cap blocks a paid model but not a free one; mode transitions NORMAL, DEGRADED, CACHE_ONLY and back; the endpoint response shape contains no secrets. Update the Phase 2 tests that pinned the unpriced-model behavior.
Constraints: nothing under frontend/.
Acceptance: `cd backend; pytest -q` and `ruff check .` pass.
Report: files changed, test results, anything noticed but not touched.
```

---

## Prompt 3a.5: Model health check and docs

```text
Read AGENTS.md first. Phase 3a, prompt 5 of 5 (last): model health check and docs. Windows machine. If the code differs from this description, stop and ask.

1. Move the model-listing logic of backend/scripts/check_models.py into backend/app/llm/health.py (`check_catalog_models(...)`: GET {base_url}/models for each provider that has a key; no completions). The script keeps working and imports it.
2. Celery beat task `llm_health_check` every 6 hours: for each chain model that its provider does not list, mark it unavailable until the next check (state from 3a.2); models listed again are cleared. Log one WARNING per missing model and one summary line. A failing list call (5xx, timeout) must NOT mark any model unavailable. Register the task in celery_app.py.
3. Add last_checked_at and the missing models to GET /api/v1/llm/status.
4. Docs, minimal edits:
   - PROJECT_CONTEXT.md section 11.6 budget layers item 4, and the Phase 1 and Phase 3a entries in section 13: remove the "cheaper standard model" and "switch to the free tier at 100%" wording; describe the free chain with failover, cooldowns, the limiter and quota-based modes.
   - Add a short subsection under section 12 describing gateway.py, limiter.py, health.py and the Redis keys they use.
   - AGENTS.md: add the new llm_* settings to the environment list, and a rule that all LLM calls go through app/llm/gateway.py.
   - Mark Phase 3a done in section 13. In docs/phases/findings-backlog.md mark the Phase 3a items done.
5. Tests for the beat task logic (a failing list call marks nothing) and the status endpoint additions.
6. Then run ONE real check: `docker compose exec -T api python -m scripts.check_models` and report the table. No other real LLM calls.

Constraints: nothing under frontend/.
Acceptance: `cd backend; pytest -q` and `ruff check .` pass.
Report: files changed, test results, the check_models table, anything noticed but not touched.
```

---

## Phase 3a done checklist

- [ ] CI green on the branch; `pytest -q` passes with and without the database
- [ ] `GET /api/v1/llm/status` shows the chain and mode
- [ ] Docs and findings backlog updated; branch merged into main

Next: Phase 3b (pipeline reliability).

# Phase 3b prompts: Pipeline reliability and config hardening

Goal: the pipeline runs end to end without silent failures, hangs or duplicate work, on a fresh machine.

Suggested location: `docs/phases/phase-03b-prompts.md`

## How to run

1. `git checkout main && git pull && git checkout -b phase-3b-reliability`
2. One prompt per Claude Code session (or `/clear` between prompts).
3. After each prompt, Claude Code commits. You check the report.
4. Paste me the reports from 3b.3, 3b.4 and 3b.5.
5. Push and merge after 3b.5.

---

## Prompt 3b.1: Small correctness fixes

```text
Phase 3b, prompt 3b.1 of 5: small correctness fixes. Stay in scope. Each fix gets a regression test (flip any existing `# NOTE:` test that recorded the old behavior).

1. Bound SQL: detectors/insider_cluster.py and detectors/news_catalyst.py build SQL from strings. Use bound parameters. No behavior change.
2. Scorer: signals/scorer.py raises KeyError on an unknown signal type. Log a warning and give it weight 0 instead.
3. Dates: tasks/backfill_history.py and tasks/ingest_price.py use date.today(), which depends on the machine timezone. Add a MARKET_TIMEZONE setting in config.py (default America/New_York) and compute "today" in that zone. Search for any other date.today() or datetime.now() without a timezone under backend/app and list them in the report; fix only these two files.
4. Config hardening in app/core/config.py: REDIS_URL becomes a SecretStr (update callers); signal weights must be non-negative; SECTOR_MAP is parsed at startup and must be a JSON object; a whitespace-only API key counts as unset.

Acceptance: pytest -q and ruff check . pass.
Commit: "Phase 3b.1: correctness fixes". Do not push.
Report: files changed, the extra naive-datetime places you found, anything noticed but not touched.
```

---

## Prompt 3b.2: Redis clients and logging

```text
Phase 3b, prompt 3b.2 of 5: Redis clients and logging. Stay in scope.

1. Redis: about ten places still call redis from_url directly without timeouts (graph.py, scan_market.py, ingest_macro.py, analyse_opportunity.py, routers/pipeline.py, events.py, demo.py; verify with rg). Move them all to the shared helpers in core/redis_client.py. Blocking reads (blpop, pubsub/SSE) must use a read timeout longer than their block time. Afterwards, rg must find from_url only inside core/redis_client.py.
2. Logging: add one logging setup (app/core/logging.py) called at API startup and in the Celery worker and beat. Level from a LOG_LEVEL setting (default INFO). One line per record with time, level, logger name, message. Never log secrets or full prompts.
3. Tests: one test that no module outside core/redis_client.py calls from_url (scan the source), and one test for the logging setup.
4. Docs: add LOG_LEVEL and MARKET_TIMEZONE to AGENTS.md section 5 and PROJECT_CONTEXT.md.

Acceptance: pytest -q and ruff check . pass.
Commit: "Phase 3b.2: shared Redis clients and logging". Do not push.
Report: files changed, anything noticed but not touched.
```

---

## Prompt 3b.3: Fresh-machine startup

```text
Phase 3b, prompt 3b.3 of 5: the stack must start cleanly on a fresh volume. Stay in scope. You do not run docker yourself: give me commands and wait for my output.

1. Migrations: add a new Alembic migration (do not edit applied ones) that runs CREATE EXTENSION IF NOT EXISTS timescaledb, ordered so a fresh database works. If the initial migration needs it before 0001, explain the safest fix and ask me before doing it.
2. docker-compose.yml: add healthchecks for timescaledb and redis; api, celery_worker and celery_beat wait for them with depends_on condition: service_healthy. Migrations run exactly once (one service or one entrypoint step), not in every container.
3. Pin dependencies: ask me to run `docker compose run --rm api pip freeze` and paste the output. Then pin every package in backend/requirements.txt to the installed versions (only the packages already listed, plus their needed pins if a direct dependency is unpinned today, like openai and httpx).
4. Pin the TimescaleDB image tag in docker-compose.yml and CI to the same exact tag.
5. Give me the exact commands to test a fresh start (down -v, up --build, then check logs and alembic current). I will paste the result.

Acceptance: pytest -q and ruff check . pass; my fresh start shows all services healthy and alembic at head.
Commit: "Phase 3b.3: fresh-start reliability and pinned deps". Do not push.
Report: files changed, the fresh-start result, anything noticed but not touched.
```

---

## Prompt 3b.4: Fan-in timeout and idempotency

```text
Phase 3b, prompt 3b.4 of 5: persona fan-in timeout and duplicate protection. Stay in scope. Before changing code, read how one opportunity flows (scan_market -> queue -> analyse_opportunity -> persona calls -> committee/CIO) and describe the fan-out and fan-in in 5 to 10 lines in your report.

1. Fan-in timeout: if not all persona verdicts arrive within PERSONA_FANIN_TIMEOUT_SECONDS (new setting), the committee runs on the verdicts it has, as long as at least PERSONA_MIN_QUORUM (new setting, default: a majority of the configured personas) arrived. Otherwise the opportunity is marked failed with a clear reason. Never hang.
2. The stored result records which personas were missing and that the result is partial. Add a migration if a column is needed.
3. Idempotency: the same opportunity (same ticker and same signal set and trading day, decide the key from the code and explain it) must not be analysed twice concurrently or re-analysed the same day. Use an atomic Redis SET NX with TTL, and a database unique constraint if the table allows it.
4. Tests with fake LLM calls: all verdicts arrive; one persona times out (partial result); too few arrive (failed); a duplicate opportunity is skipped.
5. Docs: new settings in AGENTS.md section 5 and PROJECT_CONTEXT.md; mark the fan-in and idempotency backlog items [DONE].

Acceptance: pytest -q and ruff check . pass.
Commit: "Phase 3b.4: fan-in timeout and idempotency". Do not push.
Report: the flow description, the idempotency key, files changed, anything noticed but not touched.
```

---

## Prompt 3b.5: First real end-to-end run

```text
Phase 3b, prompt 3b.5 of 5 (last): first real pipeline run with the new gateway. No new features. You do not run docker yourself: give me commands and wait for my output.

1. Give me the commands to start the full stack and trigger one pipeline run for one ticker from the configured watchlist, plus the log filters I should paste back (errors, gateway failovers, committee result).
2. From my output, check: every step ran; the LLM gateway logged which model served each persona and any failovers; the committee and CIO produced a stored result; GET /api/v1/llm/status shows sane spend and mode.
3. Fix only small bugs that block this run (each with a regression test). List anything bigger in the report and in docs/phases/findings-backlog.md under the right phase.
4. Docs: mark Phase 3b [DONE] in PROJECT_CONTEXT.md section 13 and in the backlog; update AGENTS.md section 9 "Current phase" to Phase 4.

Acceptance: one real end-to-end run succeeds; pytest -q and ruff check . pass.
Commit: "Phase 3b.5: first end-to-end run". Do not push.
Report: what ran, which models served, time taken per opportunity, bugs fixed, items added to the backlog.
```

---

## Phase 3b done checklist

- [ ] Fresh `down -v` / `up --build` works with no manual steps
- [ ] One real end-to-end run succeeded
- [ ] CI green; branch merged into main

Next: Phase 4 (four personas).

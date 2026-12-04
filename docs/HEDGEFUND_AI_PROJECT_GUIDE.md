# HedgeFund V2 — Project Understanding Guide

> **Historical snapshot.** This guide describes the system before Phase 4, when it had 7 personas. Since Phase 4.3 the committee has 4 (Buffett, Cohen, Soros, Ackman); see `PROJECT_CONTEXT.md` section 5.4.

> A code-derived guide to what this repository actually does, how it works at runtime, and how to talk about it honestly.
>
> Everything below was derived by reading the committed source. Where the code disagrees with the planning documents or with your résumé wording, the code wins and the discrepancy is called out explicitly.

---

## Read this first: three corrections before you learn anything else

Your résumé describes a different application from the one in this repository. These are not nitpicks — they change the entire story you tell in an interview.

**1. There is no ticker input. The system is a scanner, not a lookup tool.**

Nobody types a ticker anywhere. The frontend contains no `<form>`, no `<input>`, and no search box — the only interactive elements are two `<button type="button">` click handlers (`FeedItem.tsx`, `AgentVerdictPanel.tsx`). Analysis is triggered on a timer by Celery Beat scanning a hardcoded watchlist of 20 tickers. This was a deliberate product decision, stated in `.planning/PROJECT.md`:

> "**Previous version** was reactive (user inputs ticker → agents analyze). This version inverts that entirely."

This is a *better* story than the résumé version, and you should tell it that way.

**2. There is no** `SELL` **verdict anywhere in the codebase.**

The agent verdict enum is `BUY | HOLD | PASS | WAIT` (`backend/app/agents/schemas.py:24`). The final decision enum is `INVEST | MONITOR | PASS | WAIT` (`schemas.py:65`). "BUY/SELL/WAIT decision workflow" describes a vocabulary the code does not contain.

**3. The agent pipeline cannot currently complete end-to-end. There is a one-line bug that breaks every LLM call.**

`backend/app/llm/spend_tracker.py:26` prices only two models:

```python
COST_PER_MTOK: dict[str, dict[str, float]] = {
    "gpt-4o": {...},
    "gpt-4o-mini": {...},
}
```

and `calculate_call_cost` hard-fails on anything else (`spend_tracker.py:64`):

```python
if model not in COST_PER_MTOK:
    raise KeyError(f"Model '{model}' not in pricing table. ...")
```

But every persona is routed to `deepseek-reasoner` or `qwen/qwen3.6-plus-preview:free` (`analyse_opportunity.py:49-57`), and `wrapper.py:284` calls `calculate_call_cost(model, ...)` **outside any try/except**, immediately after the API call returns.

So the sequence is: LLM call succeeds → you get billed → `KeyError` → propagates up through `run_persona_node` → `PERSONA_GRAPH.ainvoke` → `_run_graph_sync` → caught by `run_persona_agent`'s `except Exception` → `self.retry(countdown=30)` → 3 retries → permanent failure. The Redis fan-in counter never reaches 7, so `run_committee` never fires, so nothing is written to `cio_decisions`, so the dashboard stays on its empty state.

There is a real irony here worth owning: the residual GPT-4o pricing table is the *only* thing still coupling this system to GPT-4o, and it is what breaks it. Section 12 explains the fix.

---



## 1. What the project does



### One sentence

An always-on pipeline that scans a watchlist of volatile small-cap stocks for statistical anomalies, routes the survivors to seven LLM investor personas that each see a deliberately different slice of the data, and mechanically aggregates their disagreement into a position recommendation with a suggested allocation.

### Recruiter-friendly

Most stock tools wait for you to ask about a company. This one works the other way round: a scheduled background worker continuously screens 20 tickers for unusual volume, price breakouts, insider buying clusters, and news catalysts. Anything that clears a scoring threshold is handed to seven AI analysts, each modelled on a famous investor — Buffett, Munger, Ackman, Cohen, Dalio, Soros, Druckenmiller. Crucially, they don't all see the same information: the Buffett agent is only shown company fundamentals, the Cohen agent only price charts, the Soros agent only news and macro data. That forced information asymmetry is what stops seven copies of the same model from agreeing with each other. Their seven independent verdicts are then combined by plain deterministic code — not another AI — into a conviction score, a risk rating, and a suggested portfolio allocation, which appear on a live Bloomberg-style dashboard that streams updates as each agent finishes.

### Detailed technical

**The business problem.** Retrieval-and-summarise stock tools have two weaknesses. First, they are reactive — the human has to already know what to look at, which means the tool adds nothing to the hardest part of investing (idea generation). Second, when you ask several LLM personas the same question with the same context, they converge, because they are the same underlying model reading the same tokens. You get the theatre of a committee with the information content of one opinion.

This project attacks both. The first is solved by inverting control: a Celery Beat schedule drives the system, not a user request. The second is solved architecturally by `DataPartitioner` (`backend/app/agents/partitioner.py`), which enforces a per-persona access-control matrix over data types *before* any prompt is rendered, so agents literally cannot converge on evidence they never saw.

**Who would use it.** Per `.planning/PROJECT.md`, a single technical user running it locally. Explicitly out of scope: multi-user, authentication, trade execution, mobile, cloud deployment. There is no auth layer and no CORS middleware in `backend/app/main.py`, which is consistent with single-user localhost use and inconsistent with anything else.

**What the user enters.** Nothing, at runtime. Configuration is the input surface, via environment variables read at import time: `WATCHLIST` (defaults to a hardcoded 20-ticker list — `SMR,OKLO,LEU,NNE,VST,IONQ,RGTI,QUBT,PLTR,RKLB,SMCI,VRT,CRSP,FSLR,CCJ,LUNR,ANET,NBIS,HIMS,KULR`), `SCAN_INTERVAL_SECONDS` (default 900), `SIGNAL_QUALITY_GATE` (default 0.35), the five `WEIGHT_`* scorer weights, and the detector thresholds. The only runtime trigger is `POST /api/v1/pipeline/run`, which is an operator endpoint with no UI button wired to it.

**What analysis it performs.** Five layers, in order:

1. **Ingestion** — four Celery Beat tasks pull OHLCV, fundamentals, insider transactions, and news from `yfinance` into TimescaleDB hypertables; a fifth caches macro indicators in Redis.
2. **Signal detection** — five SQL detectors (`backend/app/signals/detectors/`) run per ticker: volume z-score, 20-day breakout/gap, insider buy cluster, news-keyword catalyst, sector momentum.
3. **Scoring and gating** — `compute_composite_score` produces a weighted 0–1 score over *fired* signals only; `passes_gate` rejects anything below 0.35. This is the cost control: no LLM call happens for a low-quality signal.
4. **Agent analysis** — 7 personas × 1 LLM call each, in parallel Celery tasks, each on a partitioned data context.
5. **Aggregation** — asymmetric-bet scoring, variance check, regime-weighted plurality vote, and a deterministic CIO rule engine.

**What result the user receives.** A ranked list of opportunity cards, each showing: conviction score (0–100), suggested allocation %, final verdict, risk rating, time horizon, key catalysts, and a per-persona confidence bar breakdown. Clicking a feed item opens a slide-over panel adding kill conditions and each agent's full rationale, risks, and upside scenario.

**What makes it different from a normal dashboard.** A normal dashboard renders data. This renders a *process*: the React Flow graph in the left panel shows the pipeline topology with per-node status, and nodes flip from `idle` → `running` → `complete` as Redis Pub/Sub events arrive over SSE. The product is the visible reasoning trace and the structured disagreement, not the numbers.

**What "multi-agent" means specifically here.** Seven parallel, independent, single-shot LLM completions. Each has its own persona system prompt (a Markdown file), its own permitted data types, and its own model route. They do not talk to each other, do not use tools, do not loop, and have no memory. Coordination happens entirely outside the LLMs, in Python and Redis. See §5 for the honest framing of whether these are "agents."

---



## 2. Repository map



### Top level


| Path                       | Purpose                                                                                                                      |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `backend/`                 | FastAPI app, Celery workers, connectors, agents, DB layer                                                                    |
| `frontend/`                | Vite + React 19 single-page dashboard                                                                                        |
| `docker-compose.yml`       | 5 services: `timescaledb`, `redis`, `api`, `celery_worker`, `celery_beat`                                                    |
| `.planning/`               | 43 markdown files of AI-generated plans, research, and summaries. **Aspirational, frequently stale** — see the warning below |
| `package-lock.json` (root) | Empty stub: `{"packages": {}}`. Vestigial                                                                                    |


> **Warning about** `.planning/`**.** These documents describe a system built on Anthropic Claude, Polygon.io, FMP, and Next.js. None of that is what shipped. `PROJECT.md:91` specifies "Next.js + TypeScript frontend" and "Anthropic Claude claude-sonnet-4-6"; the actual frontend is a Vite SPA and the actual models are DeepSeek and Qwen. Treat `.planning/` as archaeology, not documentation. The one exception worth reading is `.planning/v1.0-MILESTONE-AUDIT.md`, which is an honest self-audit (partially outdated — see §13).



### The named components you asked about


| Concern                    | File(s)                                                                                                                                                                                                                                                                                                                                  |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Backend entry point**    | `backend/app/main.py` — `FastAPI(lifespan=...)`, `/health`, 4 routers                                                                                                                                                                                                                                                                    |
| **Frontend entry point**   | `frontend/index.html` → `src/main.tsx` → `src/App.tsx` (7 lines)                                                                                                                                                                                                                                                                         |
| **API routes**             | `routers/signals.py`, `routers/events.py`, `routers/opportunities.py`, `routers/pipeline.py`. Plus `routers/demo.py` — **written but never registered, unreachable**                                                                                                                                                                     |
| **Agent code**             | `agents/graph.py` (LangGraph), `agents/loader.py` (prompt rendering), `agents/partitioner.py` (information asymmetry), `agents/schemas.py` (Pydantic contracts), `agents/personas/*.md` (7 prompts)                                                                                                                                      |
| **Decision logic**         | `analysis/asymmetric.py`, `analysis/variance.py`, `analysis/committee.py`, `analysis/cio.py`                                                                                                                                                                                                                                             |
| **Financial connectors**   | `connectors/yfinance_connector.py` (**the only one used**), `connectors/macro_connector.py` (macro, Redis-cached), `connectors/base.py` (ABC). `connectors/fmp.py` and `connectors/massive.py` are **dead code**                                                                                                                         |
| **Database code**          | `db/models.py` (7 tables), `db/engine.py` (dual async+sync engines), `db/deps.py`, `alembic/versions/0001–0003`                                                                                                                                                                                                                          |
| **Celery tasks**           | `tasks/celery_app.py` (app + beat schedule), `tasks/ingest_{price,fundamentals,insider,news,macro}.py`, `tasks/scan_market.py`, `tasks/analyse_opportunity.py` (the core), `tasks/backfill_history.py`                                                                                                                                   |
| **Redis config**           | No dedicated module. `REDIS_URL` is read independently in 6+ files, all defaulting to `redis://redis:6379/0`. Keys: broker/backend, `opportunity_queue`, `opp:dedup:{ticker}`, `verdicts:{id}`, `verdicts_counter:{id}`, `opportunity:{id}`, `macro:indicators`, `llm:spend:{date}`, `scanner:last_`*, Pub/Sub channel `pipeline:events` |
| **OpenRouter integration** | `llm/wrapper.py:66-74` — `PROVIDER_CONFIG` maps `openrouter` → `https://openrouter.ai/api/v1`. Used by 3 of 7 personas; the other 4 hit `https://api.deepseek.com` directly                                                                                                                                                              |
| **Docker config**          | `docker-compose.yml`, `backend/Dockerfile`. **No frontend Dockerfile, no frontend service**                                                                                                                                                                                                                                              |
| **Tests**                  | **None. Zero test files in the repository.** No `pytest` in `requirements.txt`, no `.github/`, no CI                                                                                                                                                                                                                                     |




### Recommended reading order

Read these 12 files in this order and you will understand the system:

1. `docker-compose.yml` — the five processes and how they depend on each other.
2. `backend/app/tasks/celery_app.py` — the beat schedule. This is the system's clock and the real entry point.
3. `backend/app/tasks/scan_market.py` — the scan loop: detect → score → gate → enqueue.
4. `backend/app/signals/queue.py` — 18 lines; the `SET NX` dedup + `RPUSH` handoff between phases.
5. `backend/app/tasks/analyse_opportunity.py` — **the heart of the project.** 557 lines containing `consume_queue`, `fan_out`, `run_persona_agent`, `run_committee`, and `PERSONA_MODEL_MAP`.
6. `backend/app/agents/partitioner.py` — `PERSONA_DATA_ACCESS`. The single most important design idea in the repo.
7. `backend/app/agents/personas/soros.md` and `buffett.md` — read both back to back to feel the prompt divergence.
8. `backend/app/llm/wrapper.py` — provider routing, budget gate, manual JSON parsing.
9. `backend/app/analysis/committee.py` — regime weights and the plurality vote.
10. `backend/app/analysis/cio.py` — the deterministic decision tiers.
11. `frontend/src/store/pipelineStore.ts` — `handleSSEEvent`. The entire frontend data model.
12. `.planning/v1.0-MILESTONE-AUDIT.md` — the self-audit, to see which gaps were later closed.

---



## 3. Complete architecture

```mermaid
graph TB
    subgraph Browser
        UI["React 19 SPA (Vite)<br/>DashboardLayout: 3 panels"]
        Store["Zustand pipelineStore<br/>handleSSEEvent"]
        UI <--> Store
    end

    subgraph API["api container :8000"]
        FA["FastAPI app<br/>main.py"]
        R1["/api/v1/signals"]
        R2["/api/v1/events/stream (SSE)"]
        R3["/api/v1/opportunities"]
        R4["/api/v1/pipeline"]
        FA --> R1 & R2 & R3 & R4
        LS["lifespan startup:<br/>key check + backfill_if_needed"]
        FA --> LS
    end

    subgraph Beat["celery_beat container"]
        BS["Beat schedule<br/>5 ingest + scan_market"]
    end

    subgraph Worker["celery_worker container"]
        CQ["consume_queue<br/>infinite BLPOP loop"]
        SM["scan_market<br/>5 SQL detectors -> score -> gate"]
        ING["ingest_price / fundamentals<br/>insider / news / macro"]
        FO["fan_out<br/>dispatch 7 tasks"]
        RPA["run_persona_agent x7<br/>LangGraph -> LLM"]
        RC["run_committee<br/>asymmetric -> vote -> CIO"]
    end

    subgraph Redis["redis:7-alpine"]
        BR["Celery broker + backend"]
        OQ["opportunity_queue LIST"]
        VH["verdicts:id HASH<br/>verdicts_counter:id"]
        MC["macro:indicators<br/>llm:spend:date"]
        PS["pipeline:events Pub/Sub"]
    end

    subgraph DB["timescaledb latest-pg16"]
        HT["7 hypertables:<br/>price_ohlcv, fundamentals,<br/>insider_trades, news_items,<br/>detected_signals,<br/>agent_verdicts, cio_decisions"]
    end

    subgraph Ext["External APIs"]
        YF["Yahoo Finance<br/>via yfinance (no key)"]
        DS["api.deepseek.com<br/>deepseek-reasoner"]
        OR["openrouter.ai<br/>qwen3.6-plus-preview:free"]
    end

    BS -->|enqueue| BR
    BR --> SM & ING
    ING --> YF
    ING --> HT
    ING -->|macro only| MC
    SM --> HT
    SM -->|RPUSH after SET NX dedup| OQ
    CQ -->|BLPOP| OQ
    CQ -->|delay| FO
    FO -->|read enrichment| HT
    FO -->|read| MC
    FO -->|7x delay| RPA
    RPA -->|4 personas| DS
    RPA -->|3 personas| OR
    RPA -->|HSET + HINCRBY| VH
    RPA -->|publish| PS
    RPA -->|counter == 7| RC
    RC -->|HGETALL| VH
    RC -->|INSERT verdicts + decision| HT
    RC -->|publish| PS
    PS -->|subscribe| R2
    R2 -->|EventSource| Store
    R3 -->|fetch on mount| Store
    R3 --> HT

    style RPA fill:#4a3
    style RC fill:#a43
    style DS fill:#358
    style OR fill:#358
```





### Technology-by-technology



#### React (19, via Vite 6)

1. **Responsibility.** Render a single read-only dashboard that visualises pipeline state in real time.
2. **Where.** `frontend/src/` — 22 components. `App.tsx` is 7 lines: start the SSE hook, render `DashboardLayout`. That layout is a CSS grid with three fixed panels: `PipelineGraph` (React Flow), `OpportunityFeed`, `OutputDashboard`.
3. **Why useful.** The core UX requirement is "watch seven things happen concurrently without refreshing." React's declarative re-render from a Zustand store makes fan-out progress trivial to express. `@xyflow/react` gives the node-graph visualisation for free.
4. **If removed.** The backend is fully functional without it — you could consume `/api/v1/opportunities` with `curl`. You would lose the entire product thesis, which is *visible* agent reasoning. Note there is deliberately no SSR: `.planning/STATE.md` records the decision "React moved to Vite SPA (not Next.js) — no SSR needed."



#### FastAPI

1. **Responsibility.** Read API over analysis results, SSE fan-out of pipeline events, and an operator trigger endpoint. It performs **no analysis**.
2. **Where.** `backend/app/main.py` + four routers. The async SQLAlchemy session is injected via `Depends(get_session)` (`db/deps.py`).
3. **Why useful.** Two specific reasons beyond "it's fast." First, the SSE endpoint (`routers/events.py`) needs to hold many idle connections while awaiting Redis Pub/Sub messages — that is exactly what ASGI/`async def` is for, and it would need a thread per client on WSGI. Second, Pydantic response models (`OpportunitySummary`, `SignalResponse`) give typed contracts the frontend maps against.
4. **If removed.** You would lose the SSE push channel, which means the live dashboard degrades to polling. Worth noting: `Depends`, `Query(le=100)` validation, and `HTTPException(404)` are used, but **there is no request-body validation anywhere**, because no endpoint accepts a body. `POST /api/v1/pipeline/run` takes one query param, `days_back: int = 30`.



#### Celery

1. **Responsibility.** Everything that actually does work: scheduled ingestion, the scan loop, the queue consumer, the seven agent invocations, and the committee.
2. **Where.** `tasks/celery_app.py` defines the app with `broker=backend=REDIS_URL` and a `beat_schedule` of six entries. Ten tasks total. `fan_out` (`analyse_opportunity.py:404`) is the parallelism primitive: a bare `for persona in AGENTS: run_persona_agent.delay(...)`.
3. **Why useful.** Seven LLM calls against a reasoning model are slow — plausibly 30–120s each. They must not happen inside an HTTP request. Celery also gives per-task retry (`max_retries=3`), the Beat scheduler, and horizontal worker scaling for free.
4. **If removed.** You would need your own scheduler and your own worker pool. More subtly: `task_acks_late=True` and `worker_prefetch_multiplier=1` are set (`celery_app.py:31-32`), which is the correct configuration for long, expensive, non-idempotent tasks — a task is only acknowledged after completion, so a worker crash re-delivers it.



#### Redis

1. **Responsibility.** Five distinct jobs, which is worth enumerating because it is the most load-bearing component in the system:
  - **Celery broker and result backend** (`celery_app.py:12-13`)
  - **Work queue** — `opportunity_queue` LIST, `RPUSH` by the scanner, `BLPOP` by `consume_queue`
  - **Distributed fan-in counter** — `HINCRBY verdicts_counter:{id}` (`analyse_opportunity.py:200`)
  - **Shared state / cache** — `verdicts:{id}` hash, `opportunity:{id}` blob (24h TTL), `macro:indicators` (30min TTL), `llm:spend:{date}` (25h TTL)
  - **Pub/Sub event bus** — channel `pipeline:events`, publisher in `events/publisher.py`, subscriber in `routers/events.py`
2. **Why useful.** The fan-in is the interesting case. Seven independent Celery tasks need to know which one finished last, without a coordinator. `HINCRBY` is atomic, so exactly one task observes `completed >= 7` and dispatches `run_committee` — no locks, no chord, no race. `.planning/STATE.md` records this as a deliberate choice: "Celery Chord avoided — Redis HINCRBY counter fan-in pattern."
3. **If removed.** The system stops entirely. There is no in-memory or database fallback for any of the five roles.



#### TimescaleDB / PostgreSQL — **and the honest answer to "is Timescale actually used?"**

1. **Responsibility.** Durable storage for ingested market data, detected signals, agent verdicts, and CIO decisions.
2. **Where.** `db/models.py` (7 models), `alembic/versions/0001–0003`.
3. **Verdict: genuine hypertables, but only the partitioning feature.**
  **What is real.** All 7 tables are converted to hypertables by explicit SQL in the migrations, e.g. `0001_initial_schema.py:35`:
   Every table has a time column as the leading primary key component plus a `(ticker, time)` composite index. `alembic/env.py:29-36` even has an `include_object` hook to filter Timescale's internal `_hyper_*` / `_ts_chunk*` indexes out of autogenerate, which is a real operational detail you only write after hitting the problem.
   **What is absent.** Grepping the whole repo for `continuous_aggregate`, `add_retention_policy`, `add_compression_policy`, and `time_bucket` returns **zero hits in application or migration code** — the only matches are in `.planning/` prose. No continuous aggregates, no retention, no compression, no `time_bucket()`. The detector SQL uses standard PostgreSQL window functions (`AVG(...) OVER (... ROWS BETWEEN 20 PRECEDING ...)`, `LAG`, `ROW_NUMBER`) which run identically on vanilla Postgres.
   One more nuance: the `timescaledb_hypertable` entries in `__table_args__` (`db/models.py:17-19` etc.) come from the `sqlalchemy-timescaledb` dialect and only take effect via `Base.metadata.create_all()` — which this codebase never calls. Schema comes from Alembic. So those table args are effectively declarative metadata, not the mechanism.
   **How to say it:** *"Real hypertables with 7-day chunking on seven tables, so time-range queries are chunk-pruned. I didn't get as far as continuous aggregates or retention policies — the detector queries are standard window functions, so at current data volume I'd be honest that I was buying the partitioning and the migration ergonomics, not the compression."*
4. **If removed.** Plain Postgres would work today with no query changes. You would lose automatic time-partitioning, which matters at the scale this was *designed* for, not the scale it *ran* at.



#### Docker

1. **Responsibility.** Orchestrate the five backend processes with health-gated startup ordering.
2. **Where.** `docker-compose.yml`, `backend/Dockerfile` (14 lines, `python:3.12-slim`, no `CMD` — compose overrides `command` per service).
3. **Why useful.** The dependency chain is genuinely non-trivial and is expressed declaratively: `api` waits on `service_healthy` for both `timescaledb` (`pg_isready`) and `redis` (`redis-cli ping`); both Celery services wait on `api` being healthy, which guarantees `alembic upgrade head` has already run. That last point is the real win — the API container's command is `bash -c "alembic upgrade head && uvicorn ..."`, so migrations are a startup gate and workers can never boot against an unmigrated schema.
4. **If removed.** You would manually manage Postgres with the Timescale extension, Redis, and three Python processes with correct ordering. Note the stack is **incomplete**: there is no frontend service, so `docker compose up` gives you a working backend and no UI.



#### OpenRouter

1. **Responsibility.** Provide access to the Qwen model for 3 of the 7 personas.
2. **Where.** `llm/wrapper.py:71-74` (`base_url`, `OPENROUTER_API_KEY`) and `analyse_opportunity.py:50-52` (`buffett`, `munger`, `ackman` → `("openrouter", "qwen/qwen3.6-plus-preview:free")`).
3. **Why useful.** Because OpenRouter is OpenAI-API-compatible, the entire provider abstraction is a dict and a `base_url` swap — `_get_client(provider)` returns an `AsyncOpenAI` pointed at a different host. One code path, two vendors. It also gave access to a `:free`-tier model, driving marginal inference cost for 3 of 7 agents to zero.
4. **If removed.** The 3 Qwen personas would need a different provider. **Important correction for your résumé:** OpenRouter is *not* the universal gateway here. Only 3 of 7 personas use it; the other 4 call `https://api.deepseek.com` directly with `DEEPSEEK_API_KEY`. Describing the project as built "on OpenRouter" overstates it.



#### DeepSeek (`deepseek-reasoner`)

1. **Responsibility.** Reasoning model for `cohen`, `dalio`, `soros`, `druckenmiller` — and the global default (`wrapper.py:62`, `analyse_opportunity.py:61`).
2. **Where.** `PROVIDER_CONFIG["deepseek"]` → `https://api.deepseek.com`, called through `AsyncOpenAI`.
3. **Why useful.** These four personas do the most multi-step inference — Soros's prompt asks for first/second/third-order effect mapping, Dalio's asks for three probability-weighted scenarios. A chain-of-thought-native model suits that, at a fraction of frontier-model cost.
4. **If removed.** 4 of 7 agents stop. **Risk worth knowing:** the call passes `max_tokens=1024` (`wrapper.py:109`, `176`, `218`). On a reasoning model, internal reasoning tokens consume that budget, so a long deliberation can truncate the JSON payload, which then fails `json.loads` at `wrapper.py:307` and raises `LLMCallError`. This is a real failure mode independent of the pricing-table bug.



#### Qwen (`qwen/qwen3.6-plus-preview:free`)

1. **Responsibility.** Model for the three fundamentals-oriented personas.
2. **Where.** `PERSONA_MODEL_MAP` lines 50–52.
3. **Why useful.** Zero marginal cost on the free tier, and it deliberately introduces **model heterogeneity** — the committee is not seven samples from one model, so its disagreement has a second independent source beyond prompt and data.
4. **If removed.** Those three would fall back to `deepseek-reasoner` via `DEFAULT_MODEL`, and the committee would lose its cross-model diversity. Caveat: `:free` OpenRouter model slugs are rotated and rate-limited by the provider, so this exact identifier is not a stable dependency.



#### LangGraph — a technology worth mentioning that isn't on your résumé

`agents/graph.py` builds a **single-node** `StateGraph`: `START → run_persona → END`, compiled once at import (`PERSONA_GRAPH`). It adds no branching, no cycles, no conditional edges, no checkpointing. Functionally it is a typed wrapper around one async function call. Be careful claiming "LangGraph orchestration" — the honest version is *"I compiled a single-node LangGraph per persona as a seam for future multi-step reasoning; the orchestration that actually matters is Celery fan-out plus a Redis counter."* An interviewer who knows LangGraph will respect that answer and punish the other one.

---



## 4. End-to-end runtime workflow



### The one-line correction

You asked me to trace "from the user submitting a ticker." **That path does not exist.** The trace below starts where the real system starts: Celery Beat firing a timer.

### The 15 steps, in code

**0. The clock fires.** `celery_app.py:54-57` — beat schedule entry `scan-market` enqueues `app.tasks.scan_market.run` every `SCAN_INTERVAL` seconds (default 900).

**1. Which React component receives the ticker.** *None.* No component accepts input. The closest analogue is `frontend/src/App.tsx:5` — `usePipelineSSE('/api/v1/events/stream')` — which opens the stream on which ticker results will later arrive.

**2. Which API endpoint is called.** For the automated path: *none*. The scan is worker-to-worker over Redis and never touches HTTP. The manual override is `POST /api/v1/pipeline/run` (`routers/pipeline.py:27`), which `send_task`s the four ingest tasks plus `scan_market` with `countdown=15`. It is not wired to any UI element.

**3. What request body is sent.** None. `run_pipeline` takes `days_back: int = 30` as a query parameter. No endpoint in the application accepts a JSON body.

**4. How FastAPI validates the request.** For `/pipeline/run`, only `days_back` coercion to `int`. Real validation exists elsewhere: `Query(20, le=100)` caps the opportunities list (`opportunities.py:62`), `Query(50, le=500)` caps signals (`signals.py:41`), and responses are validated against `response_model`. Pydantic's serious work in this project is on **LLM output**, not HTTP input — `AgentVerdict` (`schemas.py:15`) with `confidence: int = Field(ge=0, le=100)` and a `Literal` verdict enum.

**5. Direct or Celery?** Celery, always. FastAPI never invokes an agent. The one-way boundary: `celery_app.send_task(...)` returns a task id and the request completes immediately.

**6. Detection and gating.** `scan_market.run` (`tasks/scan_market.py:40`) opens one `SyncSessionLocal`, iterates the watchlist, and calls all five detectors per ticker (lines 58-63):

- `detect_volume_spike` — 20-row rolling `AVG`/`STDDEV_SAMP` window, fires on z-score ≥ 2.0, `score = min(z/3, 1.0)`
- `detect_price_breakout` — close above 20-day high / below 20-day low, or ±3% gap vs `LAG(close)`; score 0.8 / 0.6
- `detect_sector_momentum` — 5-day return vs sector-peer median. **Effectively disabled by default:** `SECTOR_MAP = json.loads(os.environ.get("SECTOR_MAP", "{}"))` (`sector_momentum.py:15`), so `SECTOR_MAP.get(ticker)` is `None` and the function returns `None` at line 58 unless you supply the env var
- `detect_insider_cluster` — ≥2 distinct insiders with `trade_type='buy'` in 30 days
- `detect_news_catalyst` — headline `ILIKE` against 8 keywords in 48h, with recency decay `max(0.2, 1 - hours/48)`

Then `compute_composite_score(raw_signals)` (`signals/scorer.py:19`) — note the denominator is the sum of weights for *fired* signals only, so a ticker firing one strong signal isn't penalised for the four that stayed quiet. Then `passes_gate(composite)` against `SIGNAL_QUALITY_GATE` (0.35). Every fired signal is written to `detected_signals` via `session.merge` regardless of gate outcome, which preserves rejected signals for later false-positive analysis.

**7. Enqueue with deduplication.** `enqueue_opportunity` (`signals/queue.py:21`):

```python
dedup_key = f"opp:dedup:{ticker}"
is_new = r.set(dedup_key, "1", nx=True, ex=_DEDUP_TTL_SECONDS)  # 3600s
if not is_new:
    return False
r.rpush(OPP_QUEUE_KEY, json.dumps(payload, default=str))
```

Atomic `SET NX EX` — one ticker, one analysis per hour, regardless of how many scans fire.

**8. The consumer.** `consume_queue` (`analyse_opportunity.py:442`) is an **infinite loop** doing `r.blpop(OPP_QUEUE_KEY, timeout=30)`, started automatically by the `@worker_ready.connect` signal handler (`celery_app.py:62-65`). On dequeue it calls `fan_out.delay(opportunity)`.

> This task never returns, so it **permanently occupies one worker slot** for the life of the container. That fact drives the concurrency analysis in §8.

**9. Enrichment and partitioning prep.** `fan_out` (line 404) builds `opportunity_id = f"{ticker}:{detected_at}"`, then calls `_restructure_for_partitioner` (line 231), which is where the agents' actual evidence is assembled. It maps signal types into five data-type buckets, then runs four real DB queries: latest `Fundamentals` row; last 20 `PriceOHLCV` bars within 30 days; up to 10 `NewsItem` rows within 7 days; up to 20 `InsiderTrade` rows within 90 days. Then it reads `MacroConnector(r).get_indicators()` from the Redis cache, wrapped in try/except with a `None`-filled fallback dict carrying `"note": "Macro data unavailable — cache miss or fetch failure"`. Finally `fan_out` stores the raw opportunity at `opportunity:{id}` with a 24h TTL so `run_committee` can retrieve it without relying on task arguments.

**10. Which agents run, on which models, and how concurrently.** All seven, every time:

```python
for persona in AGENTS:
    run_persona_agent.delay(opportunity_id, persona, data_context)
```

Seven separate Celery messages → genuinely concurrent *at the task level*, bounded by worker concurrency (§8). Routing per `PERSONA_MODEL_MAP`: `buffett`/`munger`/`ackman` → OpenRouter Qwen; `cohen`/`dalio`/`soros`/`druckenmiller` → DeepSeek `deepseek-reasoner`.

**11. Inside one agent task.** `run_persona_agent` (line 144) publishes `AGENT_STARTED`, then `_run_graph_sync` bridges sync Celery into async via `asyncio.run(PERSONA_GRAPH.ainvoke(...))` — with a `nest_asyncio` fallback on `RuntimeError`. (`nest_asyncio` is **not in** `requirements.txt`, so that fallback would `ImportError` in the container.) Inside the graph node, `llm_call_with_persona_parsed` (`wrapper.py:211`):
   a. Budget pre-flight — `SpendTracker.async_check_budget(0.005)`; raises `BudgetExceededError` if today's `llm:spend:{date}` would exceed `$10.00`.
   b. `DataPartitioner().partition_raw(persona, data_context)` — strips every data-type key not in that persona's allow-set.
   c. `PersonaLoader().render_persona(persona, partitioned)` — reads the Markdown file, substitutes `{{data_context_json}}` with `json.dumps(..., indent=2, default=str)`.
   d. `AsyncOpenAI(base_url=..., api_key=...).chat.completions.create(...)` with `max_tokens=1024`.
   e. `calculate_call_cost(model, ...)` **→** `KeyError`**.** Pipeline stops here today (see the opening section).
   f. *(If it got past e:)* strip ````json`fences,`json.loads`, force` parsed["persona"] = persona_name`,` AgentVerdict(**parsed)`.

**12. Persist and fan in.** `HSET verdicts:{id} {persona} {json}`, `EXPIRE` 24h, then:

```python
completed = int(r.hincrby(f"verdicts_counter:{opportunity_id}", "count", 1))
...
if completed >= AGENT_COUNT:   # 7
    run_committee.delay(opportunity_id)
```

Publishes `AGENT_COMPLETE` with verdict and confidence.

**13. How outputs are combined, and how the decision is selected.** `run_committee` (line 472) runs an 11-step deterministic pipeline — full detail in §6. Summary: `HGETALL` verdicts → parse to `AgentVerdict` → `compute_variance_score` (warn only) → load opportunity from Redis → `evaluate_asymmetric` → `aggregate_committee` (regime detection + weighted conviction + plurality vote) → publish `COMMITTEE_COMPLETE` → `make_cio_decision` → publish `DECISION_MADE` → persist → delete the three Redis keys.

**14. What is stored.** In one `SyncSessionLocal` transaction: seven `AgentVerdictRecord` rows (PK `analysed_at, opportunity_id, persona`, full verdict JSON in a `Text` column) and one `CIODecisionRecord` (PK `decided_at, opportunity_id`), both via `session.merge`, then one `commit()`.

**15. How the frontend receives it.** Two independent paths, no polling:

- **Push:** `publish_event` → Redis `pipeline:events` → `routers/events.py` `pubsub.listen()` → `EventSourceResponse` yields `{"event": "pipeline", "data": ...}` → `usePipelineSSE` `addEventListener('pipeline', ...)` → `handleSSEEvent` → Zustand → re-render.
- **Pull (once):** `useOpportunities` on `OutputDashboard` mount does `GET /api/v1/opportunities?limit=10`, then `Promise.allSettled` over `GET /api/v1/opportunities/{id}` for each.



### Sequence diagram

```mermaid
sequenceDiagram
    participant Beat as celery_beat
    participant W as celery_worker
    participant DB as TimescaleDB
    participant R as Redis
    participant LLM as DeepSeek / OpenRouter
    participant API as FastAPI
    participant FE as React SPA

    Note over FE,API: On page load
    FE->>API: EventSource GET /api/v1/events/stream
    API->>R: SUBSCRIBE pipeline:events
    FE->>API: GET /api/v1/opportunities?limit=10
    API->>DB: SELECT cio_decisions ORDER BY conviction DESC
    API-->>FE: [OpportunitySummary]

    Note over Beat,W: Every SCAN_INTERVAL (900s)
    Beat->>R: enqueue scan_market.run
    R->>W: deliver
    W->>DB: 5 detectors per ticker (window-function SQL)
    W->>DB: merge DetectedSignal rows
    W->>W: compute_composite_score -> passes_gate
    W->>R: SET NX opp:dedup:TICKER
    W->>R: RPUSH opportunity_queue

    Note over W: consume_queue blocks on BLPOP
    R-->>W: opportunity payload
    W->>W: fan_out.delay()
    W->>DB: _restructure_for_partitioner (4 queries)
    W->>R: GET macro:indicators
    W->>R: SET opportunity:ID (24h)

    loop 7 personas in parallel
        W->>R: PUBLISH AGENT_STARTED
        R->>API: message
        API-->>FE: SSE -> node status running
        W->>W: partition_raw + render_persona
        W->>LLM: chat.completions.create (max_tokens=1024)
        LLM-->>W: JSON verdict
        rect rgb(255, 220, 220)
        W->>W: calculate_call_cost() -> KeyError (current bug)
        end
        W->>R: HSET verdicts:ID persona
        W->>R: HINCRBY verdicts_counter:ID
        W->>R: PUBLISH AGENT_COMPLETE
        R->>API: message
        API-->>FE: SSE -> node complete + feed item
    end

    Note over W: last task sees counter == 7
    W->>W: run_committee.delay(ID)
    W->>R: HGETALL verdicts:ID
    W->>W: variance -> asymmetric -> regime weights -> plurality vote
    W->>R: PUBLISH COMMITTEE_COMPLETE
    W->>W: make_cio_decision (deterministic tiers)
    W->>R: PUBLISH DECISION_MADE
    R->>API: message
    API-->>FE: SSE -> CIO node + OpportunityCard
    W->>DB: 7 AgentVerdictRecord + 1 CIODecisionRecord
    W->>R: DEL verdicts / counter / opportunity
```





### What happens if any step fails


| Failure point                       | Actual behaviour                                                                                                                                               | Citation                                       |
| ----------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------- |
| yfinance fetch for one ticker       | Caught per ticker, appended to `errors[]`, loop continues. Task returns success                                                                                | `ingest_price.py:59`                           |
| One macro symbol unavailable        | `_safe_fetch_latest_close` returns `None`; `fetch_and_cache` merges the previous cached value for that key                                                     | `macro_connector.py:27`, `183-187`             |
| Whole macro fetch fails             | `ingest_macro` calls `self.retry(countdown=60)`, max 2                                                                                                         | `ingest_macro.py:57`                           |
| One detector raises                 | Caught per ticker in `scan_market`; that ticker is skipped, scan continues                                                                                     | `scan_market.py:109`                           |
| Duplicate ticker within 1h          | `SET NX` returns false, silently not enqueued, logged as "duplicate"                                                                                           | `queue.py:34`                                  |
| Redis down                          | Total outage. Broker, queue, counter, cache, and event bus all fail                                                                                            | no fallback path                               |
| Daily LLM budget hit                | `BudgetExceededError` before the call → `run_persona_agent` retries 3× → task fails → committee never runs                                                     | `wrapper.py:230-237`                           |
| LLM API error                       | Wrapped in `LLMCallError` → retry 3× with 30s backoff → permanent failure                                                                                      | `wrapper.py:274`, `analyse_opportunity.py:189` |
| Malformed / truncated LLM JSON      | `json.loads` or `AgentVerdict(**parsed)` raises → `LLMCallError` → 3 retries → failure                                                                         | `wrapper.py:306-317`                           |
| **One agent permanently fails**     | **Counter never reaches 7.** `run_committee` **never runs. The opportunity is silently lost.** No timeout, no partial-quorum path, no dead-letter              | `analyse_opportunity.py:223`                   |
| Opportunity blob missing from Redis | Graceful: reconstructs `{"ticker", "detected_at"}` stub from the compound id and continues (degrades regime detection to `default`)                            | `analyse_opportunity.py:536-546`               |
| Low inter-agent variance            | Logs a warning, **does not block**                                                                                                                             | `analyse_opportunity.py:524-530`               |
| SSE connection drops                | `es.onerror` sets status `disconnected`; browser `EventSource` auto-reconnects. **Events emitted while disconnected are lost forever** — Pub/Sub has no replay | `usePipelineSSE.ts:53`                         |
| REST hydration fails                | `console.warn` only; panel shows "No opportunities analyzed yet". No UI error state                                                                            | `useOpportunities.ts:139`                      |


---



## 5. Agent architecture



### All seven agents

Common to every agent: input is the restructured opportunity dict; system prompt is a versioned Markdown file with `{{data_context_json}}` interpolated; **tools: none** — no function calling, no retrieval, no code execution, no memory, no multi-turn; output is a JSON object validated against `AgentVerdict`; validation is `json.loads` + Pydantic (`Literal` verdict enum, `confidence` bounded 0–100, five required list/string fields).


| Agent           | Data partition (`PERSONA_DATA_ACCESS`)                          | Provider / model               | Prompt framework                                                                                             | Verdicts offered       |
| --------------- | --------------------------------------------------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------------------ | ---------------------- |
| `buffett`       | `fundamentals` only                                             | OpenRouter / Qwen              | Moat, management, intrinsic value, ≥25% margin of safety                                                     | BUY/HOLD/PASS          |
| `munger`        | `fundamentals` + `news`                                         | OpenRouter / Qwen              | Inversion, pricing power, "Lollapalooza" convergence, simplicity test                                        | BUY/HOLD/PASS          |
| `ackman`        | `fundamentals` + `insider_trades`                               | OpenRouter / Qwen              | Datable catalyst, FCF quality, capital misallocation, insider conviction                                     | BUY/HOLD/PASS          |
| `cohen`         | `price_action` only                                             | DeepSeek / `deepseek-reasoner` | Trend, volume confirmation, key levels, momentum, ≥2:1 R/R                                                   | BUY/HOLD/PASS          |
| `dalio`         | `price_action` + `news`                                         | DeepSeek / `deepseek-reasoner` | Cycle position, narrative, risk-on/off, 3 probability-weighted scenarios                                     | BUY/HOLD/PASS          |
| `soros`         | `news` + `price_action` + `macro_indicators`                    | DeepSeek / `deepseek-reasoner` | Chaos classification, 1st/2nd/3rd-order effects, sentiment trajectory, contagion vs damage, re-entry trigger | BUY/HOLD/PASS/**WAIT** |
| `druckenmiller` | `news` + `price_action` + `macro_indicators` + `insider_trades` | DeepSeek / `deepseek-reasoner` | Regime classification, sector beneficiaries, chaos discount, insider signal, explicit entry/exit             | BUY/HOLD/PASS/**WAIT** |


Each prompt also carries a **negative constraint block**. Buffett's:

> **You CANNOT access and MUST NOT reference:** Price history, OHLCV data, technical indicators, volume patterns / News headlines... / Insider trading data... / Macro indicators...
> **If asked about any of the above, state:** "That data is not in my purview. I focus solely on business fundamentals."

This is belt-and-braces: the partitioner removes the data, *and* the prompt tells the model to refuse it. Good defensive prompt design, and a nice thing to point at in an interview.

### Soros and Druckenmiller specifically

These two were added after the original five (`ROADMAP.md` Phase 3 says "all five investor persona agents"; `AGENTS` in `analyse_opportunity.py:38` lists seven). They are also the only two personas with access to `macro_indicators`, and the only two whose prompts define a `WAIT` verdict — which is precisely why `WAIT` gets veto power in the committee (§6).

**Soros** is built on reflexivity. The framework asks the model to classify the chaos event type, map first/second/third-order effects, place sentiment on a four-stage trajectory (Early Panic → Peak Fear → Exhaustion → Recovery), distinguish sentiment contagion from genuine fundamental damage, and name a concrete re-entry trigger ("Enter when VIX drops below X"). It sees macro but is explicitly forbidden fundamentals and insider data.

**Druckenmiller** is built on capital preservation. It classifies the macro regime as Stable / Transitioning / Acute Chaos, with an explicit instruction that Acute Chaos means "default stance is PASS or WAIT on most opportunities regardless of individual merit." It then asks which sectors structurally win or lose under the regime, whether a chaos discount applies, and — uniquely among the macro pair — reads **insider trades** as a smart-money confirmation signal. That extra data type is the concrete mechanism by which it diverges from Soros.

### Where the "distinct reasoning styles" actually come from


| Mechanism                    | Real?                           | Evidence                                                                                                                                                                                                                        |
| ---------------------------- | ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Different prompts**        | **Yes, substantially**          | 7 hand-written Markdown files, 47–68 lines each, with distinct analytical frameworks, distinct verdict semantics, distinct time-horizon units (Cohen: days/weeks; Buffett: 5–10 years), and distinct negative-constraint blocks |
| **Different data**           | **Yes — mechanically enforced** | `PERSONA_DATA_ACCESS` (`partitioner.py:37-46`); `partition_raw` strips restricted keys before rendering. Buffett cannot see price data even if the model wanted to                                                              |
| **Different models**         | **Yes**                         | 3 personas on Qwen via OpenRouter, 4 on `deepseek-reasoner` (`PERSONA_MODEL_MAP`)                                                                                                                                               |
| **Different decision logic** | **Yes, downstream**             | `REGIME_WEIGHTS` (`committee.py:39-84`) gives each persona a different influence multiplier per regime — Soros 1.6 in chaos vs 0.7 in fundamental; Buffett the mirror image                                                     |
| **Different tools**          | **No**                          | No agent has any tool. Zero function-calling, zero retrieval                                                                                                                                                                    |
| **Only different names**     | **No**                          | This would be an unfair characterisation                                                                                                                                                                                        |


**So: four of the six mechanisms are real and load-bearing.** This is the strongest genuine claim in the project and you should lean on it hard.

### Are these really "agents"?

Be precise, because this is the question a strong interviewer will ask.

**What they are not.** Not agents in the tool-using, ReAct, plan-act-observe sense. Each is exactly one `chat.completions.create` call. No loop, no tool, no state, no memory, no ability to request more data, no inter-agent communication. The `data_gaps` field in `AgentVerdict` is telling: an agent can *report* that it lacked data, but cannot go get it.

**What they are.** A multi-agent *system* at the orchestration level: seven independently-prompted, independently-data-scoped, independently-modelled inference units, executed as concurrent distributed tasks, coordinated by an atomic counter, with a weighted aggregation layer. The agency lives in the Python and Redis, not in the LLMs.

**The one-sentence answer to give:** *"They're parallel single-shot LLM calls, not tool-using agents — the multi-agent property is that each one has a different prompt, a different enforced data partition, and a different model, plus a weighted aggregation layer. I'd call it a multi-agent committee architecture rather than an agentic system, and the honest limitation is that no agent can ask for more data — it can only declare a gap."*

### Supervisor, router, aggregator, voting, final decision

All four exist. **None of them is an LLM.**


| Role                          | Implementation                                                                                                                                                                                                     | LLM?   |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------ |
| **Router**                    | `get_persona_model_config` (`analyse_opportunity.py:64`) — dict lookup, logs a warning and falls back to `deepseek-reasoner` on miss                                                                               | No     |
| **Supervisor / orchestrator** | `fan_out` + the `HINCRBY` counter. No central coordinator process                                                                                                                                                  | No     |
| **Voting**                    | `aggregate_committee` (`committee.py:192`) — regime-weighted conviction plus plurality tally with a WAIT veto                                                                                                      | No     |
| **Aggregator layers**         | `evaluate_asymmetric` (`asymmetric.py:22`), `compute_variance_score` (`variance.py:31`)                                                                                                                            | No     |
| **Final decision agent**      | `make_cio_decision` (`cio.py:38`) — pure `if/elif` tiers. The module docstring states it plainly: *"Translates a CommitteeReport into a CIODecision using pure deterministic rules — no LLM call, no randomness."* | **No** |


The "CIO" is a rules engine with an evocative name. Say so — it's a *strength*: the final number is reproducible and auditable, which is exactly what you want at the point where an LLM system emits a capital-allocation recommendation.

---



## 6. BUY/SELL/WAIT decision



### Correcting the vocabulary

Three distinct enums, none containing `SELL`:

```
Agent verdict       (schemas.py:24) : BUY | HOLD | PASS | WAIT
Committee consensus (schemas.py:42) : BUY | HOLD | PASS | SPLIT | WAIT
CIO final verdict   (schemas.py:65) : INVEST | MONITOR | PASS | WAIT
```

`SELL` appears only in **frontend** styling helpers that will never match — `OpportunityCard.tsx:22`, `AgentBreakdown.tsx:41`, `OpportunitySheet.tsx:31` all handle a `'SELL'` case for a value the backend cannot emit. Dead branches, and evidence of frontend/backend drift.

### Step by step

**Does each agent produce a separate recommendation?** Yes. One `AgentVerdict` per persona with independent `verdict`, `confidence` (0–100), `rationale`, `key_metrics_used`, `risks`, `upside_scenario`, `time_horizon`, `data_gaps`. Each is stored separately in Redis and later as its own DB row.

**Regime detection first.** `detect_regime` (`committee.py:93`) keyword-matches the opportunity's `signal_type` values, plus news headlines for chaos words, into counts for `chaos` / `macro` / `fundamental` / `momentum`, takes the max, and returns `default` if all counts are zero. In practice, with only five possible signal types, the mapping is largely fixed: `volume_spike`/`price_breakout` → `momentum`, `sector_momentum` → `macro`, `insider_cluster`/`news_catalyst` → `fundamental`. `chaos` requires chaos keywords in news headlines and so fires rarely.

**Weighted conviction.** `committee.py:231-239`:

```python
for v in verdicts:
    w = weights_map.get(v.persona.lower(), 1.0)
    weighted_sum += v.confidence * w
    total_weight += w
weighted_conviction = weighted_sum / total_weight
```

Note carefully: this weights **confidence only, not direction**. A `PASS` at confidence 90 pushes conviction *up*, identically to a `BUY` at 90. Conviction measures "how sure is the committee, on average" — not "how bullish." Direction is handled separately by the vote. This is a genuine design subtlety and a great thing to volunteer in an interview as something you'd revisit.

**How disagreements are resolved.** `committee.py:242-259`:

```python
if vote_counts.get("WAIT", 0) >= 2:
    consensus = "WAIT"          # WAIT veto
else:
    plurality = max(vote_counts, key=lambda k: vote_counts[k])
    consensus = plurality if vote_counts[plurality] >= 4 else "SPLIT"
```

Three rules: (1) two or more `WAIT` votes veto everything — only Soros and Druckenmiller can cast `WAIT`, so this is a deliberate macro-timing override; (2) otherwise a strict majority of 4-of-7 is required for consensus; (3) anything else is `SPLIT`. Dissenters are then labelled — for a clear consensus, everyone who disagrees; for a `SPLIT`, only those outside the top two vote buckets.

**Is the final decision an LLM or deterministic code?** Fully deterministic, in `make_cio_decision`:

```
conviction_score = round(weighted_conviction)

allocation tiers:  >=80 -> 8.0% | >=65 -> 5.0% | >=50 -> 3.0% | >=35 -> 1.5% | else 0%
  if asymmetric_flag: allocation = min(base * 1.5, 10.0)

risk_rating from variance (std dev of confidence):
  >25 -> VERY_HIGH | >15 -> HIGH | >8 -> MEDIUM | else LOW

time_horizon    = statistics.mode(agent horizons), first element on tie
key_catalysts   = unique upside_scenario from BUY verdicts, max 5
kill_conditions = risks from agents sorted ASCENDING by confidence, max 5

final_verdict:
  consensus == WAIT                       -> WAIT    (allocation forced to 0.0)
  consensus == BUY   and conviction >= 40 -> INVEST
  consensus == BUY                        -> MONITOR
  consensus == SPLIT and conviction >= 40 -> MONITOR
  consensus == HOLD                       -> MONITOR
  conviction >= 45                        -> MONITOR
  otherwise                               -> PASS
```

Two details worth noticing. `kill_conditions` deliberately draws from the **least confident** agents first (`sorted_by_conf = sorted(report.verdicts, key=lambda v: v.confidence)`) — the reasoning being that the doubters name the risks that matter. And `risk_rating` is derived from *inter-agent disagreement*, not from market volatility: high variance means the committee couldn't agree, which is treated as risk. That is a defensible and unusual choice.

**Do confidence scores exist?** Yes, at three levels: per-agent `confidence` (0–100, LLM self-reported, Pydantic-bounded); committee `weighted_conviction` (float) and `variance_score` (std dev); CIO `conviction_score` (rounded int) and `suggested_allocation_pct`. Caveat to state out loud: the base number is an LLM's self-assessed confidence, which is not calibrated against realised outcomes. There is no backtest anywhere in the repo.

**How is invalid model output handled?** In layers: markdown fence stripping → `json.loads` → forced `parsed["persona"] = persona_name` → `AgentVerdict(**parsed)` with `Literal` and range constraints. Any failure raises `LLMCallError` carrying the first 200 chars of the raw response, which triggers 3 Celery retries. **No repair prompt, no reask, no partial-parse salvage.** A persistently malformed persona kills the whole opportunity, because the counter never reaches 7.

**What does** `WAIT` **mean?** It is a *timing* verdict, not a directional one, and only the two macro personas can cast it. Soros's definition: "Opportunity looks interesting but timing is unclear — specify re-evaluation period in rationale." Druckenmiller's: "Macro regime is transitioning — opportunity looks interesting but timing is premature." Semantically: *the thesis may be right, but not yet.* Two such votes force `consensus = WAIT` → `final_verdict = WAIT` → `suggested_allocation_pct = 0.0`. This is the cleanest piece of domain modelling in the project — it encodes that "no position right now" and "bad idea" are different conclusions.

**What data affects the decision?** Directly: the seven `confidence` values (conviction), the seven `verdict` values (consensus), `upside_scenario` and `risks` strings (catalysts/kill conditions), `time_horizon` values (mode), and `asymmetric_flag`. Indirectly: signal types drive regime → weights. And upstream, the partitioned financial data shapes each verdict. Note what does *not* enter the arithmetic: `composite_score` from the scanner is stored and passed through but never used in the decision math.

**Does it explain why?** Yes, via pass-through, not generation. The `OpportunitySheet` renders conviction, allocation, risk, horizon, key catalysts, kill conditions, and each agent's rationale/risks/upside. But `cioSummary` is always empty: the sheet reads `decision['cio_summary'] ?? decision['summary']` (`OpportunitySheet.tsx:125`) and `CIODecision` **has neither field**. So the narrative synthesis slot exists in the UI and is never filled. The explanation is the seven rationales plus the numbers, not a written thesis.

### Worked example: hypothetical ticker `OKLO`

Using only real code paths.

1. `scan_market` runs. `detect_volume_spike` fires with z-score 2.7 → `score = min(2.7/3, 1.0) = 0.9`. `detect_price_breakout` fires `breakout_up` → `score = 0.8`. Others return `None` (`sector_momentum` because `SECTOR_MAP` is `{}`).
2. `compute_composite_score`: weights `volume_spike=0.25`, `price_breakout=0.25`. `weighted_sum = 0.9*0.25 + 0.8*0.25 = 0.425`; `total_weight = 0.5`; composite `= 0.85`.
3. `passes_gate(0.85)` → `0.85 >= 0.35` → true. Two rows written to `detected_signals` with `passed_gate=True`.
4. `SET NX opp:dedup:OKLO` succeeds → `RPUSH` payload. `opportunity_id = "OKLO:2026-09-11T14:30:00+00:00"`.
5. `consume_queue` pops it; `fan_out` enriches from the DB and Redis macro cache; 7 tasks dispatched.
6. Both signals map to `momentum_keywords`, so `detect_regime` → `"momentum"`. Weights: `cohen 1.5`, `dalio 1.2`, `druckenmiller 1.1`, `soros 1.0`, `ackman 1.0`, `munger 0.8`, `buffett 0.7`.
7. Suppose the verdicts come back: `cohen BUY 85`, `dalio BUY 70`, `druckenmiller BUY 65`, `ackman BUY 60`, `soros HOLD 50`, `munger PASS 40`, `buffett PASS 35`.
8. `weighted_conviction = (85*1.5 + 70*1.2 + 65*1.1 + 60*1.0 + 50*1.0 + 40*0.8 + 35*0.7) / 7.3 = 466.0 / 7.3 ≈ 63.8`.
9. Votes: BUY 4, HOLD 1, PASS 2, WAIT 0. No WAIT veto; plurality BUY with 4 ≥ 4 → `consensus = "BUY"`. Dissent: `["soros", "munger", "buffett"]`.
10. `evaluate_asymmetric`: BUY count 4 ≥ 3, avg BUY confidence `(85+70+65+60)/4 = 70.0 ≥ 70` → **asymmetric**, `payoff_multiple = "3x-5x"` (since 70 < 80), `probability_score = 0.70`.
11. `compute_variance_score` = std dev of `[85,70,65,60,50,40,35]` ≈ 17.6 → `> 15` → `risk_rating = "HIGH"`. Also `17.6 >= 8.0`, so `is_committee_valid` is true — no sycophancy warning.
12. `make_cio_decision`: `conviction = 64`. Tier `>=50` → base 3.0%; asymmetric → `min(3.0*1.5, 10.0) = 4.5%`. `consensus == "BUY"` and `64 >= 40` → `final_verdict = "INVEST"`. `key_catalysts` = the 4 BUY `upside_scenario` strings. `kill_conditions` = risks from buffett (35) first, then munger (40), up to 5.
13. Persisted: 7 `agent_verdicts` rows + 1 `cio_decisions` row (`conviction_score=64`, `suggested_allocation_pct=4.5`, `final_verdict='INVEST'`).
14. `DECISION_MADE` published → SSE → `handleSSEEvent` builds an `Opportunity`, `isApproval` is true (`INVEST` ∈ the approval set) → emerald feed item + `OpportunityCard` showing `OKLO · INVEST · HIGH · 64 conviction · 4.5% allocation`.

---



## 7. Market and macro data



### Every external data source

There are exactly **two**, and both are Yahoo Finance via the `yfinance` library. No API key is required for either. No other data provider is reachable in running code.

#### Source 1 — `YFinanceConnector` (per-ticker data → TimescaleDB)

`backend/app/connectors/yfinance_connector.py`, implementing the `DataConnector` ABC.


| Method                 | yfinance call                                  | Stored in        | Schedule                   | Freshness policy                   |
| ---------------------- | ---------------------------------------------- | ---------------- | -------------------------- | ---------------------------------- |
| `fetch_ohlcv`          | `Ticker.history(start, end, auto_adjust=True)` | `price_ohlcv`    | every 300s (`days_back=1`) | upsert via `session.merge`         |
| `fetch_fundamentals`   | `Ticker.info`                                  | `fundamentals`   | daily 06:00 UTC            | skips ticker if a row is < 24h old |
| `fetch_insider_trades` | `Ticker.insider_transactions`                  | `insider_trades` | daily 07:00 UTC            | skips ticker if a row is < 7d old  |
| `fetch_news`           | `Ticker.news`                                  | `news_items`     | every 900s                 | dedup by lowercased headline       |


Plus `backfill_history.py`, run **synchronously inside the FastAPI** `lifespan` **startup hook**: if any watchlist ticker has fewer than 30 bars, it fetches 60 days for all 20 tickers before the app finishes booting.

#### Source 2 — `MacroConnector` (market-wide indicators → Redis only)

`backend/app/connectors/macro_connector.py`. Symbols (`TICKERS`, line 107):


| Indicator          | Symbol     | Fetch method                                          | Notes                                                                                      |
| ------------------ | ---------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| VIX                | `^VIX`     | `history(period="2d")`, last close                    | Classified by `classify_fear_level`: <20 `low`, <30 `elevated`, <40 `high`, else `extreme` |
| 10Y Treasury       | `^TNX`     | last close                                            |                                                                                            |
| "2Y" Treasury      | `^IRX`     | last close                                            | **Mislabelled — see below**                                                                |
| S&P 500            | `^GSPC`    | `history(period="5d")`, pct change of last two closes | Daily % change only, not level                                                             |
| DXY                | `DX-Y.NYB` | last close                                            |                                                                                            |
| Crude oil          | `CL=F`     | last close                                            | WTI front-month futures                                                                    |
| Yield curve spread | derived    | `treasury_10y − treasury_2y`                          | `classify_yield_curve`: <0 `inverted`, <0.5 `flat`, <1.5 `normal`, else `steep`            |


> **Accuracy issue you should know before an interview.** The dict key is `"treasury_2y"` but the symbol is `^IRX`, which is the **13-week Treasury bill**, not the 2-year note. The code's own comment is honest about it — `"treasury_2y": "^IRX",  # 13-Week Treasury Bill (proxy for short-term)` — but the derived field is named `yield_curve_spread` and the classifier thresholds are the conventional 10Y–2Y ones. So the reported spread is 10Y minus 13-week, and the inversion thresholds are being applied to a different curve segment than they were designed for. Don't claim "10Y-2Y yield curve"; say "a 10-year versus short-bill spread, using the 13-week bill as the short-end proxy." Owning this detail will land far better than being caught by it.

**Caching.** `MACRO_CACHE_KEY = "macro:indicators"`, `MACRO_CACHE_TTL = 1800` (30 min), refreshed by `ingest_macro` every 900s — TTL is deliberately double the refresh interval as a safety margin. `get_indicators()` is cache-first: read Redis; on miss, fetch and cache; on fetch failure, return whatever is cached. `fetch_and_cache` also does per-key merging, substituting the previous cached value for any field that came back `None`.

Two consequences worth stating: **all seven agents in one committee round read the same macro snapshot**, which is exactly what you want for comparability across personas. And macro data is **never written to TimescaleDB** — it lives only in Redis and is therefore lost on a Redis restart, and cannot be queried historically.

### Verification of each indicator you asked about


| Item                 | Present?                                | Where                                                                                                                                                                              |
| -------------------- | --------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| VIX                  | Yes                                     | `^VIX` + `classify_fear_level`                                                                                                                                                     |
| Treasury yields      | Yes, with the `^IRX` caveat above       | `^TNX`, `^IRX`, derived spread                                                                                                                                                     |
| DXY                  | Yes                                     | `DX-Y.NYB` → `usd_index_dxy`                                                                                                                                                       |
| S&P 500              | Yes, as daily % change only             | `^GSPC` → `sp500_daily_change_pct`                                                                                                                                                 |
| Crude oil            | Yes                                     | `CL=F` → `crude_oil_price`                                                                                                                                                         |
| Stock prices         | Yes                                     | `fetch_ohlcv` → `price_ohlcv` hypertable                                                                                                                                           |
| Company fundamentals | Yes — 7 fields                          | `pe_ratio`, `revenue`, `net_income`, `eps`, `debt_to_equity`, `free_cash_flow`, `market_cap`                                                                                       |
| News                 | Yes, headline + summary + url           | `news_items`                                                                                                                                                                       |
| **Sentiment**        | **No — column exists, never populated** | `NewsItem.sentiment` is in the model and migration; nothing writes it. `news_catalyst.py:6` says so explicitly: *"Does NOT filter on sentiment column — sentiment is unpopulated"* |




### Dead connectors

`connectors/fmp.py` (189 lines, Financial Modeling Prep) and `connectors/massive.py` (114 lines, Polygon-compatible) are complete, careful implementations with `tenacity` retry decorators and `httpx` clients — and **neither class is ever instantiated outside its own file.** Both constructors do `os.environ["FMP_API_KEY"]` / `os.environ["MASSIVE_API_KEY"]`, which would `KeyError` anyway. `yfinance_connector.py`'s docstring records the migration: *"Replaces both FMPConnector ... and MassiveConnector ... with a single zero-cost connector. No API key required."*

Worth mentioning as a real engineering decision: because both had been written against the `DataConnector` ABC, swapping the entire data layer to a different vendor changed only the constructor calls in the five ingest tasks. That is the abstraction paying off.

### How macro data reaches the prompt

```
ingest_macro (beat, 900s)
  -> MacroConnector.fetch_and_cache()      # yfinance -> Redis, TTL 1800
fan_out
  -> MacroConnector.get_indicators()        # cache-first read
  -> categorised["macro_indicators"].append(indicators)
     + injects this opportunity's sector_momentum signals into the same dict
run_persona_agent -> partition_raw(persona, ctx)
  -> keeps "macro_indicators" ONLY for soros and druckenmiller
render_persona
  -> json.dumps(..., indent=2) substituted into {{data_context_json}}
```

So the macro block is literally pretty-printed JSON inside the Soros and Druckenmiller system prompts, and is stripped from the other five.

### Is "real-time macro-data connector" accurate?

**No.** Three independent reasons:

1. `_safe_fetch_latest_close` uses `history(period="2d")` and takes the last row — that is a **daily bar close**, not a live quote. Intraday, you get today's (or yesterday's) close, not the current tick.
2. Yahoo Finance is itself typically delayed for many instruments and is not a real-time market data feed.
3. There are two caching layers between fetch and use: a 30-minute Redis TTL, and a 15-minute refresh cadence. An agent can read a snapshot up to ~30 minutes old.

**Accurate wordings, best to worst for you:**

- ✅ *"Scheduled macro-data connector refreshing six market-wide indicators every 15 minutes into a Redis-cached snapshot"* — precise and impressive.
- ✅ *"Latest-available market context"* / *"on-demand market-data integration"* — safe.
- ⚠️ *"Live market context"* — defensible only if you immediately clarify "latest daily close, refreshed on a 15-minute schedule."
- ❌ *"Real-time"* — will not survive one follow-up question.

The genuinely strong claim here is not freshness, it is **architecture**: a cache-first connector with per-field stale-value fallback, a shared snapshot guaranteeing all seven agents reason over identical macro state, and derived classification (`fear_level`, `yield_curve_state`) so the LLM receives interpreted regime labels rather than raw floats.

---



## 8. Asynchronous processing



### Sync vs async, using this project

**If this were synchronous:** the browser would `POST /analyse`, and that HTTP handler would run 5 SQL detectors, 4 enrichment queries, and 7 sequential LLM calls against a reasoning model. At even 30s per call that is 3.5+ minutes in one request — past every default proxy and browser timeout, holding a worker thread the whole time, with no progress visible and any failure losing all prior work.

**As actually built:** the trigger is a timer, not a request. Work happens in a separate process. The HTTP layer only ever does fast reads (`GET /api/v1/opportunities`) and holds a cheap idle SSE connection. Progress is pushed per-agent as it completes, so the UI shows seven nodes lighting up individually rather than a spinner. And because `task_acks_late=True`, a worker crash mid-analysis redelivers that task instead of losing it.

### Why analysis runs asynchronously

Latency (7 slow LLM calls), scheduling (the system is timer-driven, so there is no request to respond to), resilience (per-task retry and redelivery), and cost isolation (a budget breach fails one task, not a user-facing request).

### What the Celery task actually contains

Ten registered tasks. The four in `analyse_opportunity.py` are the interesting ones:


| Task                | Role                                                                                                                                                           | Retries                                           |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- |
| `consume_queue`     | Infinite `BLPOP` loop on `opportunity_queue`; calls `fan_out.delay` per item. Auto-started by `@worker_ready.connect`                                          | none (`bind=True` only, never calls `self.retry`) |
| `fan_out`           | Builds `opportunity_id`, runs `_restructure_for_partitioner` (4 DB queries + macro read), stores `opportunity:{id}` in Redis, dispatches 7 `run_persona_agent` | none                                              |
| `run_persona_agent` | Publishes `AGENT_STARTED`; `asyncio.run(PERSONA_GRAPH.ainvoke(...))`; `HSET` verdict; `HINCRBY` counter; publishes `AGENT_COMPLETE`; triggers committee at 7   | `max_retries=3, countdown=30`                     |
| `run_committee`     | The 11-step aggregation, persistence, and Redis cleanup                                                                                                        | none                                              |


The five ingest tasks and `scan_market` declare `max_retries` but mostly catch exceptions per-ticker and never call `self.retry`, so the declaration is decorative. `ingest_macro` is the exception — it genuinely does `raise self.retry(exc=exc, countdown=60)`.

### Do multiple agents genuinely execute in parallel?

**At the task level, yes. At the process level, probably not — and this nuance is the single best thing you can say about this project in a systems interview.**

The dispatch is genuinely seven independent messages:

```python
for persona in AGENTS:
    run_persona_agent.delay(opportunity_id, persona, data_context)
```

These are seven separate broker messages, executable on seven different workers on seven different machines. Nothing serialises them.

But in the shipped configuration:

- `docker-compose.yml` runs **one** `celery_worker` service: `celery -A app.tasks.celery_app worker --loglevel=info`, with no `--concurrency` flag, so Celery defaults to prefork with `concurrency = CPU count`.
- `worker_prefetch_multiplier=1` (`celery_app.py:32`) means each child process holds at most one task — correct for long tasks, and it prevents one process hoarding the queue.
- `consume_queue` **runs forever**, so it permanently consumes one of those child processes.

Effective agent parallelism is therefore **(CPU count − 1)**. On a 2-core laptop that is 1 — the seven agents execute essentially **sequentially**. On an 8-core machine, 7 run concurrently and the fan-out behaves as designed.

The fix is one line — `--concurrency=8` on the worker command, or better, a dedicated worker for the consumer on its own queue. The design is correct; the deployment configuration doesn't realise it.

### What Redis stores


| Key / structure                                          | Type              | TTL    | Purpose                                  |
| -------------------------------------------------------- | ----------------- | ------ | ---------------------------------------- |
| Celery internals                                         | lists/hashes      | —      | broker queues and result backend         |
| `opportunity_queue`                                      | LIST              | none   | work queue; `RPUSH` / `BLPOP`            |
| `opp:dedup:{ticker}`                                     | STRING            | 3600s  | idempotency guard                        |
| `opportunity:{id}`                                       | STRING (JSON)     | 86400s | raw opportunity for `run_committee`      |
| `verdicts:{id}`                                          | HASH persona→JSON | 86400s | accumulating agent results               |
| `verdicts_counter:{id}`                                  | HASH `count`      | 86400s | **atomic fan-in counter**                |
| `macro:indicators`                                       | STRING (JSON)     | 1800s  | shared macro snapshot                    |
| `llm:spend:{YYYY-MM-DD}`                                 | STRING float      | 90000s | daily budget accumulator (`INCRBYFLOAT`) |
| `scanner:last_pass_rate` / `last_scan_at` / `last_total` | STRING            | 3600s  | instrumentation for `/pipeline/status`   |
| `pipeline:events`                                        | Pub/Sub channel   | n/a    | event bus to SSE                         |




### How task status is tracked

Not through Celery. The result backend is configured (`backend=REDIS_URL`) but **no code ever reads a task result** — `AsyncResult` appears nowhere. `POST /api/v1/pipeline/run` returns task ids that nothing can subsequently query.

Real status tracking is **event-based**: four event types published to `pipeline:events` (`AGENT_STARTED`, `AGENT_COMPLETE`, `COMMITTEE_COMPLETE`, `DECISION_MADE`), plus a coarse `GET /api/v1/pipeline/status` that reports `last_scan_at`, `last_pass_rate`, `tickers_scanned`, and `queue_depth` from the Redis instrumentation keys.

### How the frontend knows a task is complete

SSE push, with no polling anywhere (grep confirms no `setInterval` in `frontend/`). `handleSSEEvent` (`pipelineStore.ts:143`) maps each event to state mutations; `DECISION_MADE` is the terminal one that builds a full `Opportunity` and inserts it into `outputRankings`.

Two honest gaps: Redis Pub/Sub is fire-and-forget with no replay, so any event published while no SSE client is connected is **lost permanently** — the only recovery is a page reload triggering REST hydration. And the graph's `scanner`, `signal_detector`, and `quality_gate` nodes are **never updated**, because no event type corresponds to them; they display `idle` forever.

### Retries and timeouts

**Retries:** only `run_persona_agent` (3 × 30s) and `ingest_macro` (2 × 60s) genuinely retry. `tenacity` retry decorators exist on the FMP and Massive connectors — both dead code.

**Timeouts: essentially absent.** No `task_time_limit` or `task_soft_time_limit` in the Celery config. No `timeout=` on the `AsyncOpenAI` client. The `httpx` clients have `timeout=30.0` but are unreachable. So **a hung DeepSeek request blocks a worker process indefinitely**, with no watchdog. Given the worker has few slots and one is already taken by `consume_queue`, one hung call can stall the pipeline. This is the most important missing piece of operational hardening, and the fix is two config lines.

### Failure matrix


| Failure                           | Consequence                                                                                                                                                                                                                |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Redis down**                    | Complete outage — broker, queue, counter, cache, and events all gone. No degraded mode                                                                                                                                     |
| **Celery worker down**            | API and dashboard keep serving historical rows from Postgres; no new analysis. Beat keeps enqueueing, so work accumulates in the broker and drains on restart. `task_acks_late=True` means in-flight tasks are redelivered |
| **Celery beat down**              | Nothing is ever scheduled. Workers idle. Silent — no alert                                                                                                                                                                 |
| **LLM provider down**             | 3 retries per agent, then failure. Counter stalls, committee never runs, opportunity lost. Meanwhile `opp:dedup:{ticker}` blocks retry of that ticker for an hour                                                          |
| **Data provider (yfinance) down** | Per-ticker errors collected, task still returns success. Detectors then run over stale data and simply fire less. **Fails quiet, not loud**                                                                                |
| **Budget exceeded**               | `BudgetExceededError` before the call; same stall path as an LLM outage                                                                                                                                                    |
| **Postgres down**                 | `_restructure_for_partitioner` raises inside `fan_out`, which has no retry → the opportunity is dropped. API read endpoints 500                                                                                            |




### What if the same request is submitted twice?

Three independent layers, which is genuinely good design:

1. **Queue-level:** `SET NX EX 3600` on `opp:dedup:{ticker}` — the same ticker cannot be enqueued twice within an hour, even across many scans. This is the primary LLM-cost guard.
2. **Ingest-level:** `session.merge()` everywhere plus composite time+ticker primary keys means re-ingesting the same bar is an upsert, not a duplicate.
3. **Freshness skips:** `ingest_fundamentals` skips tickers with data < 24h old; `ingest_insider` skips < 7 days.

One real hole: if the *same* `opportunity_id` were somehow processed twice, `run_committee` computes `now = datetime.now(timezone.utc)` fresh, and `analysed_at` / `decided_at` are part of the primary keys — so `session.merge` inserts **new** rows rather than updating. Results are append-only per run, not idempotent across runs.

---



## 9. Data persistence



### The seven tables

All seven are TimescaleDB hypertables with 7-day chunks. All primary keys lead with the time column.


| Table              | Primary key                              | Written by                         | Contents                                                                       |
| ------------------ | ---------------------------------------- | ---------------------------------- | ------------------------------------------------------------------------------ |
| `price_ohlcv`      | `(timestamp, ticker)`                    | `ingest_price`, `backfill_history` | open, high, low, close, volume, source                                         |
| `fundamentals`     | `(timestamp, ticker)`                    | `ingest_fundamentals`              | pe_ratio, revenue, net_income, eps, debt_to_equity, free_cash_flow, market_cap |
| `insider_trades`   | `(timestamp, ticker)`                    | `ingest_insider`                   | insider_name, trade_type, shares, trade_value                                  |
| `news_items`       | `(timestamp, ticker)`                    | `ingest_news`                      | headline, summary, article_url, `sentiment` **(never populated)**              |
| `detected_signals` | `(detected_at, ticker, signal_type)`     | `scan_market`                      | score, composite_score, passed_gate, `detail` JSON-in-Text, source             |
| `agent_verdicts`   | `(analysed_at, opportunity_id, persona)` | `run_committee`                    | verdict, confidence, `verdict_json` (full `AgentVerdict`)                      |
| `cio_decisions`    | `(decided_at, opportunity_id)`           | `run_committee`                    | conviction_score, suggested_allocation_pct, final_verdict, `decision_json`     |


> **A schema smell worth being able to defend.** `insider_trades` and `news_items` use `(timestamp, ticker)` as the PK. One ticker can plausibly have two insider transactions or two news items with the same timestamp — the second would silently overwrite the first via `session.merge`. `insider_name` / `headline` should be in the key. Naming this yourself in an interview is a strong move.



### What information is saved, and when

Records are created at three distinct moments:

1. **Ingestion time** — market data upserted on the beat schedule (5min price, 15min news/macro, daily fundamentals/insider). Macro is the exception: **Redis only, never persisted.**
2. **Scan time** — every fired signal is written, `passed_gate` true *or* false, so the rejected population is preserved for later threshold tuning.
3. **Committee time** — 7 verdict rows + 1 decision row, in a single transaction at the very end of `run_committee`.

There is no `UPDATE`-in-place anywhere. Everything is append/upsert via `session.merge`. Nothing is ever deleted except by `POST /api/v1/pipeline/run`, which does `DELETE FROM detected_signals WHERE source = 'demo'` — cleanup for the demo router that is itself unreachable.

A structural consequence: intermediate state is never persisted. Individual verdicts live in Redis with a 24h TTL and are only durably written *after* all seven succeed. If six of seven agents succeed, all six results are discarded when the TTL expires. There is no partial-analysis record.

### How analysis history is retrieved


| Query              | Endpoint                                                       | Implementation                                                                                                                                                 |
| ------------------ | -------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ranked decisions   | `GET /api/v1/opportunities?limit=20&final_verdict=`            | `select(CIODecisionRecord).order_by(desc(conviction_score)).limit(limit)`; `risk_rating` is parsed out of `decision_json` with a graceful `"UNKNOWN"` fallback |
| Full breakdown     | `GET /api/v1/opportunities/{id}`                               | Decision row + all `agent_verdicts` for that id ordered by persona; `404` if absent                                                                            |
| Signals            | `GET /api/v1/signals?ticker=&signal_type=&passed_gate=&limit=` | Ordered by `detected_at desc`. **No frontend consumer**                                                                                                        |
| Signals per ticker | `GET /api/v1/signals/{ticker}`                                 | Same. **No frontend consumer**                                                                                                                                 |


Note the ranking is by `conviction_score DESC` with **no time filter** — a high-conviction decision from weeks ago outranks a fresh moderate one, forever.

### Time-series data and Timescale features

**Stored as time series:** all seven tables. **Queried as time series:** `price_ohlcv` (20-row rolling windows, `LAG`, `ROW_NUMBER`), `news_items` (48h window), `insider_trades` (30d window), plus the enrichment lookbacks in `_restructure_for_partitioner` (30d prices, 7d news, 90d insider).

**Timescale-specific features used:** hypertable creation with `chunk_time_interval => INTERVAL '7 days'` — and that is all. Confirmed absent repo-wide: continuous aggregates, retention policies, compression policies, `time_bucket()`. The `alembic/env.py` `include_object` hook filtering `_hyper_`* indexes is a genuine Timescale-awareness detail, though.

### Does data survive a container restart?

**Postgres: yes.** `docker-compose.yml` declares a named volume:

```yaml
volumes:
  - timescaledb_data:/var/lib/postgresql/data
```

So price history, signals, verdicts, and decisions all persist across `docker compose down && up`. Only `docker compose down -v` destroys them.

**Redis: no.** The `redis:7-alpine` service has **no volume**. Everything in Redis is ephemeral. On restart you lose: queued opportunities, in-flight verdict hashes and counters (so any analysis mid-flight is permanently stranded — no timeout will ever complete it), the macro cache, today's accumulated LLM spend (**the budget gate resets to $0**), the dedup guards, and all scanner instrumentation. For a broker plus cache this is a defensible choice; for the spend ceiling it is a real cost-control hole.

### Relationships

There are **no foreign keys anywhere.** Tables are joined by convention.

```mermaid
erDiagram
    PRICE_OHLCV      }o--|| TICKER : "ticker"
    FUNDAMENTALS     }o--|| TICKER : "ticker"
    INSIDER_TRADES   }o--|| TICKER : "ticker"
    NEWS_ITEMS       }o--|| TICKER : "ticker"
    DETECTED_SIGNALS }o--|| TICKER : "ticker"
    DETECTED_SIGNALS ||..o{ AGENT_VERDICTS : "via opportunity_id (no FK)"
    AGENT_VERDICTS   }o--|| CIO_DECISIONS  : "opportunity_id (no FK)"
```




| From                   | To               | Join key                                      | Enforced?                                                   |
| ---------------------- | ---------------- | --------------------------------------------- | ----------------------------------------------------------- |
| All four market tables | each other       | `ticker`                                      | No — no `tickers` table exists; the watchlist is an env var |
| `detected_signals`     | `agent_verdicts` | `opportunity_id == f"{ticker}:{detected_at}"` | No — a string built in `fan_out`                            |
| `agent_verdicts`       | `cio_decisions`  | `opportunity_id`                              | No                                                          |


The `opportunity_id` design — `"OKLO:2026-09-11T14:30:00+00:00"` — is a composite natural key encoding two fields in one string. It works and is human-readable, but the frontend has to string-split it to recover the ticker (`useOpportunities.ts:60`, `OpportunitySheet.tsx:112`) precisely because `CIODecision` has no `ticker` field. A `ticker` column on `cio_decisions` would remove three workarounds.

---



## 10. Frontend and user experience



### What the user sees and does

One screen. No routing (`react-router` is not a dependency), no login, no forms. A dark, monospaced, Bloomberg-styled dashboard filling the viewport: a header bar with an SSE connection dot, and a three-column grid — `minmax(0,1fr) 320px 380px`.

The user's entire interaction vocabulary is: **watch**, and **click a feed item** to open a detail panel. That's it. Everything else is push.

### Main pages and components


| Component                              | Panel   | Purpose                                                                                                              | Backend dependency                   |
| -------------------------------------- | ------- | -------------------------------------------------------------------------------------------------------------------- | ------------------------------------ |
| `App.tsx`                              | —       | 7 lines: starts SSE, renders layout                                                                                  | `/api/v1/events/stream`              |
| `DashboardLayout.tsx`                  | shell   | Header + 3-column grid; renders SSE status from `useSSEStore`                                                        | —                                    |
| `PipelineGraph.tsx`                    | left    | React Flow canvas with `Background`, `Controls`, `MiniMap`; `nodeTypes`/`edgeTypes` registered at module level       | driven by SSE only                   |
| `AgentNode` / `GateNode` / `StageNode` | left    | Status-styled nodes; `GateNode` uses yellow for running to distinguish filtering from analysis                       | —                                    |
| `AnimatedFlowEdge.tsx`                 | left    | SVG `animateMotion` dot travelling the edge path when `data.active`                                                  | —                                    |
| `OpportunityFeed.tsx`                  | middle  | Three derived sections: Highest Conviction (top 3 decisions), Live Feed (20 most recent), Rejected (5)               | SSE-populated store                  |
| `FeedItem.tsx`                         | middle  | `<button>` that sets `selectedOpportunityId`                                                                         | —                                    |
| `OpportunitySheet.tsx`                 | overlay | Radix Dialog side panel: conviction / allocation / risk tiles, horizon, catalysts, kill conditions, per-agent panels | `GET /api/v1/opportunities/{id}`     |
| `AgentVerdictPanel.tsx`                | overlay | Expand/collapse per persona with a `ConfidenceBar`                                                                   | —                                    |
| `OutputDashboard.tsx`                  | right   | Ranked cards + "N active" badge; calls `useOpportunities` once                                                       | `GET /api/v1/opportunities?limit=10` |
| `OpportunityCard.tsx`                  | right   | Ticker, verdict badge, risk badge, conviction, allocation/horizon/upside grid, catalysts, agent bars                 | —                                    |
| `AgentBreakdown.tsx`                   | right   | One row per persona: colour dot, name, CSS confidence bar, score, verdict                                            | —                                    |




### Form submission

**None exists.** Grepping `frontend/` for `<input`, `<form`, `onSubmit`, `type="text"`, and `type="search"` returns zero matches. `ticker` appears exclusively as read-only display data. This is the single largest divergence from your résumé's description.

### API communication

Native `fetch` and `EventSource` only — no axios, no TanStack Query. No `VITE_*` environment variables; URLs are relative and resolved by the Vite dev proxy:

```ts
server: { proxy: { '/api': 'http://localhost:8000' } }
```

The complete set of three calls:


| Endpoint                         | Method | Caller                                          | Feature it powers                    |
| -------------------------------- | ------ | ----------------------------------------------- | ------------------------------------ |
| `/api/v1/events/stream`          | SSE    | `usePipelineSSE` (from `App.tsx`)               | live graph, live feed, live rankings |
| `/api/v1/opportunities?limit=10` | GET    | `useOpportunities` on `OutputDashboard` mount   | initial ranked cards                 |
| `/api/v1/opportunities/{id}`     | GET    | `fetchOpportunityDetail` and `OpportunitySheet` | detail panel                         |


> Because URLs are relative and there is **no CORS middleware** in `main.py`, a production build served from a different origin would be blocked. This app only works behind the Vite dev proxy (or a reverse proxy putting both on one origin).



### Loading and task-progress states

There is no task-progress concept — no progress bar, no percentage, no "3 of 7 agents done" counter. Progress is expressed *spatially*: agent nodes in the graph change colour as `AGENT_STARTED` / `AGENT_COMPLETE` arrive, and feed items accumulate.

Explicit states that exist: SSE status dot (`CONNECTING` yellow-pulse / `CONNECTED` emerald-pulse / `DISCONNECTED` grey) in the header; a `Loader2` spinner in `OpportunitySheet` while the detail fetch is in flight. That is the complete inventory of loading UI.

Empty states are better covered: "No opportunities analyzed yet" with an icon (`OutputDashboard`), "No approved opportunities yet", "Waiting for events…", "None" (`OpportunityFeed`), "Awaiting agent analysis..." (`OpportunityCard`).

### Error handling

Thin. `OpportunitySheet` is the only component with a user-visible error path — "Opportunity not found." for a 404 or any fetch rejection. `useOpportunities` failures produce only `console.warn` ("backend may not be running") and the panel silently shows its empty state. `usePipelineSSE` `onerror` sets the status dot and warns to console, relying on the browser's automatic `EventSource` reconnect. Notably, `NodeStatus` includes `'error'` and all three node components style it — but **no code path ever assigns it.**

### Charts

**No charting library is used.** `package.json` contains no `recharts`, `chart.js`, `d3`, `@nivo`, `victory`, or `plotly` — the `d3-`* packages in the lockfile are transitive dependencies of `@xyflow/react` for pan/zoom. What look like charts are CSS divs with a computed width:

```tsx
<div className={`h-1 rounded-full ${barColor}`} style={{ width: `${barWidth}%` }} />
```

There is **no price chart anywhere** — the app ingests 60 days of OHLCV and never plots it. Do not claim data visualisation beyond the node graph and confidence bars.

### State management

Zustand, two stores, no Context, no Redux:

- `usePipelineStore` (`store/pipelineStore.ts`) — `{ nodes, edges, feedItems, outputRankings, selectedOpportunityId }` with actions `onNodesChange`, `updateNodeStatus`, `addFeedItem`, `setOutputRankings`, `handleSSEEvent`, `setSelectedOpportunity`. Caps: 100 feed items, 10 rankings.
- `useSSEStore` (`hooks/usePipelineSSE.ts`) — just `{ status, setStatus }`.

Two performance decisions are deliberate and worth citing: every component subscribes to a **narrow slice** (`usePipelineStore((s) => s.outputRankings)`) so graph node drags don't re-render the feed; and the dagre layout is computed **once at module load**, not per render (`const { nodes: initialNodes, edges: initialEdges } = getLayoutedElements(...)`).

### Frontend/backend drift to be aware of


| Issue                           | Detail                                                                                                                                                                                               |
| ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Pipeline graph is static        | 12 nodes and 17 edges hardcoded in `pipelineStore.ts`. Topology never derives from backend data                                                                                                      |
| Three nodes never light up      | `scanner`, `signal_detector`, `quality_gate` have no corresponding event type — permanently `idle`                                                                                                   |
| Two personas lack styling       | `PERSONA_CONFIG` and `PERSONA_COLORS` define only the original five; `soros` and `druckenmiller` fall through to a generic grey fallback                                                             |
| `SELL` branches are dead        | Three components style a verdict the backend cannot emit                                                                                                                                             |
| `AGENT_COMPLETE` feed items 404 | Their id is `${persona}-${ticker}-${Date.now()}`, not the real `opportunity_id`. Clicking one always shows "Opportunity not found." Only `DECISION_MADE` items (id = `opportunityId`) open correctly |
| `cioSummary` always empty       | Read from `decision['cio_summary'] ?? decision['summary']`; `CIODecision` has neither field                                                                                                          |
| `expectedUpside` always `—`     | In the `Opportunity` type and rendered, never supplied by the backend                                                                                                                                |
| Duplicated types                | `NodeStatus` and `PipelineNodeData` are defined in `types/pipeline.ts` **and** redefined in `pipelineStore.ts`; the former are never imported                                                        |
| Not containerised               | No `frontend/Dockerfile`, no compose service. Must run `npm run dev` separately                                                                                                                      |


`frontend/broll/*.html` (five standalone 1080×1920 files) are social-video marketing assets — self-contained HTML/CSS with no JS framework and no API calls. Not part of the application.

---



## 11. Docker and deployment



### Every service in Docker Compose


| Service         | Image / build                       | Port           | Depends on                                      | Env                                                                                      | Volume                                      | Command                                                                             |
| --------------- | ----------------------------------- | -------------- | ----------------------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------------- | ----------------------------------------------------------------------------------- |
| `timescaledb`   | `timescale/timescaledb:latest-pg16` | none published | —                                               | `POSTGRES_USER=hedge`, `POSTGRES_PASSWORD=${POSTGRES_PASSWORD}`, `POSTGRES_DB=hedgefund` | `timescaledb_data:/var/lib/postgresql/data` | default entrypoint                                                                  |
| `redis`         | `redis:7-alpine`                    | none published | —                                               | none                                                                                     | **none — fully ephemeral**                  | default                                                                             |
| `api`           | build `./backend`                   | `8000:8000`    | `timescaledb` + `redis`, both `service_healthy` | `env_file: .env`                                                                         | none                                        | `bash -c "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000"` |
| `celery_worker` | build `./backend`                   | none           | `api` `service_healthy`                         | `env_file: .env`                                                                         | none                                        | `celery -A app.tasks.celery_app worker --loglevel=info`                             |
| `celery_beat`   | build `./backend`                   | none           | `api` `service_healthy`                         | `env_file: .env`                                                                         | none                                        | `celery -A app.tasks.celery_app beat --loglevel=info`                               |


All five use `restart: unless-stopped`.

**Health checks:** `pg_isready -U hedge -d hedgefund` every 10s (5 retries, 30s start period); `redis-cli ping` every 10s; `curl -f http://localhost:8000/health` every 15s (3 retries, 20s start period).

**Startup relationship.** The ordering is the most thoughtful part of the compose file: neither Celery service can boot until `api` reports healthy, and `api` only becomes healthy after `alembic upgrade head` completes. So workers can never execute against an unmigrated schema. A caveat: `_run_historical_backfill()` runs **synchronously inside the FastAPI** `lifespan` **hook**, fetching 60 days for 20 tickers from yfinance before the app serves traffic — with a 20s start period and 3×15s retries, a slow backfill can make the healthcheck flap and delay the workers.

**Environment variables.** `.env` is required (`env_file: .env` on three services) and is `.gitignore`d, and **there is no** `.env.example`. Nothing runs out of a fresh clone. From reading the code, the required and optional variables are:

*Required:* `DATABASE_URL` (`os.environ["DATABASE_URL"]` in `db/engine.py` and `alembic/env.py` — hard crash if missing), `POSTGRES_PASSWORD`, `DEEPSEEK_API_KEY`, `OPENROUTER_API_KEY`.
*Optional with defaults:* `REDIS_URL`, `WATCHLIST`, `SCAN_INTERVAL_SECONDS`, `SIGNAL_QUALITY_GATE`, `OPPORTUNITY_DEDUP_TTL_SECONDS`, `VOLUME_ZSCORE_THRESHOLD`, `GAP_THRESHOLD`, `MIN_INSIDER_CLUSTER_SIZE`, `INSIDER_CLUSTER_WINDOW_DAYS`, `NEWS_CATALYST_KEYWORDS`, `SECTOR_MAP`, `SECTOR_MOMENTUM_THRESHOLD`, `SECTOR_MIN_COVERAGE`, the five `WEIGHT_`*, `AGENT_VARIANCE_THRESHOLD`.

The startup hook `_check_api_keys()` logs an error for missing LLM keys but **does not** prevent boot — the failure surfaces later, per LLM call, as `LLMCallError`.

### Was this deployed?

**No. It was containerised and run locally. Nothing more.**

Evidence, all negative:

- No `Procfile`, no `railway.json`/`render.yaml`/`fly.toml`/`vercel.json`/`netlify.toml`, no `k8s/`, no Helm chart, no Terraform, no nginx config.
- No `.github/` — no CI, no build pipeline, no image publishing.
- No frontend Dockerfile and no frontend compose service, so the stack **cannot** serve a UI on its own.
- No CORS middleware, no auth, no TLS, no secret management — all incompatible with a public deployment.
- Single git commit ("Initial commit") on `main`. No release tags, no deploy history.
- `.planning/PROJECT.md` lists **"Cloud deployment — local Docker Compose only for v1"** under *Out of Scope*, and under Constraints: **"Deployment: Local only — Docker Compose. No cloud infra required."**

Was it *prepared* for external deployment? Partially, and honestly so. Genuinely deployment-ready: multi-service containerisation, health-gated startup ordering, migrations as a startup gate, full env-var configuration, a named volume for durable state, `restart: unless-stopped`. Genuinely missing: any frontend serving story, CORS, auth, secret management, Redis persistence, resource limits, log aggregation, and any CI.

**Say:** *"Fully containerised as a five-service Docker Compose stack with health-gated startup and Alembic migrations as a boot gate — run locally. I never deployed it to a cloud platform; local-only was an explicit scope decision for a single-user tool."* Never say "deployed."

### Safe commands

Run from the repository root. **You must create** `.env` **first** (it is gitignored and there is no template):

```powershell
# One-time: create .env with the required variables (never commit this file)
# DATABASE_URL=postgresql+asyncpg://hedge:<password>@timescaledb:5432/hedgefund
# POSTGRES_PASSWORD=<password>
# REDIS_URL=redis://redis:6379/0
# DEEPSEEK_API_KEY=<key>
# OPENROUTER_API_KEY=<key>

# Start the backend stack (no UI — the frontend is not in compose)
docker compose up -d

# Watch startup ordering and health
docker compose ps

# Logs
docker compose logs -f                   # everything
docker compose logs -f api               # migrations, startup checks, routing table
docker compose logs -f celery_worker     # agent routing, LLM cost lines, committee output
docker compose logs -f celery_beat       # schedule ticks

# Verify the API
curl http://localhost:8000/health
curl "http://localhost:8000/api/v1/pipeline/status"
curl "http://localhost:8000/api/v1/opportunities?limit=5"
curl "http://localhost:8000/api/v1/signals?limit=10"

# Manually trigger ingest + scan (the only runtime trigger that exists)
curl -X POST "http://localhost:8000/api/v1/pipeline/run?days_back=30"

# Frontend — separate terminal, NOT in compose
cd frontend
npm install
npm run dev            # Vite dev server, proxies /api to localhost:8000

# Inspect Redis state
docker compose exec redis redis-cli LLEN opportunity_queue
docker compose exec redis redis-cli GET macro:indicators
docker compose exec redis redis-cli KEYS "verdicts*"

# Inspect the database
docker compose exec timescaledb psql -U hedge -d hedgefund -c "\dt"
docker compose exec timescaledb psql -U hedge -d hedgefund -c "SELECT * FROM timescaledb_information.hypertables;"
docker compose exec timescaledb psql -U hedge -d hedgefund -c "SELECT ticker, count(*) FROM price_ohlcv GROUP BY ticker;"

# Tests: there are none. Type-checking the frontend is the closest available check:
cd frontend; npx tsc -b --noEmit

# Stop
docker compose stop                      # pause, keep containers
docker compose down                      # remove containers, KEEP the data volume
# docker compose down -v                 # DESTRUCTIVE — deletes timescaledb_data
```

---



## 12. Important design decisions and limitations



### The decisions worth defending

**Why multiple persona agents?** Not for novelty — to manufacture disagreement. A single LLM asked "is this a buy?" gives one opinion with unknown variance. Seven differently-framed, differently-informed opinions give you a *distribution*, and the spread is itself a signal: `compute_variance_score` feeds directly into `risk_rating`, so "the analysts couldn't agree" becomes a machine-readable risk output. The personas also encode genuinely different and mutually incompatible investment philosophies (Buffett thinks in decades and ignores price; Cohen thinks in days and ignores everything but price), so their disagreement is structural rather than stochastic.

**Why information asymmetry?** This is the project's best idea, and it exists because of a specific failure mode: give seven LLM calls the same context and they converge, because they are the same model reading the same tokens. Prompting alone doesn't fix it — a persona told to "be a value investor" will still be swayed by a dramatic price chart in its context. `PERSONA_DATA_ACCESS` makes convergence *impossible by construction* for evidence an agent cannot see. `variance.py` then instruments whether it worked, with `AGENT_VARIANCE_THRESHOLD` as an explicit sycophancy alarm (warn-only, by design — `.planning/STATE.md`: "variance is informational").

**Why asynchronous processing?** Seven reasoning-model calls cannot fit in an HTTP request. More fundamentally, the system is timer-driven: there is no request to respond to. Async also buys per-agent retry and, with `task_acks_late=True`, crash redelivery.

**Why Redis and Celery?** Celery for the scheduler (Beat replaces a cron sidecar), mature retry semantics, and horizontal worker scaling. Redis because it was *already* required as the broker, and then solved four more problems with no new infrastructure: the work queue (`BLPOP` for backpressure-free blocking consumption), the atomic fan-in counter (`HINCRBY` — exactly one task observes the 7th increment, no locks, no chord), the shared cache (one macro snapshot for all seven agents, one spend counter across all workers), and the event bus (Pub/Sub → SSE). Note the deliberate rejection of Celery chords, recorded in `.planning/STATE.md`: chords need a result backend and have known reliability issues under worker loss; a counter is simpler and observable with `redis-cli`.

**Why TimescaleDB?** One engine for both relational and time-series needs, avoiding a second datastore. `.planning/STATE.md`: "TimescaleDB (not plain PostgreSQL) — handles both relational and time-series in one engine." Be honest that at the scale actually reached, plain Postgres would have been indistinguishable — you bought hypertable partitioning and headroom, not compression or continuous aggregates.

**Why OpenRouter?** OpenAI-API compatibility makes multi-provider routing a `base_url` swap, so `_get_client(provider)` is eight lines and supports two vendors with one code path. It also unlocked a `:free`-tier model for 3 of 7 agents.

**Why DeepSeek and Qwen?** Cost and diversity. `deepseek-reasoner` provides chain-of-thought-native inference for the four personas whose frameworks demand multi-step analysis, at a small fraction of frontier pricing. Qwen on the free tier zeroes the marginal cost of the other three. And because the committee spans two model families, its disagreement has a third independent source beyond prompt and data. This is what your résumé bullet about GPT-4o is gesturing at, and the defensible framing is *cost architecture*: a quality gate that prevents most LLM calls entirely, plus a hard Redis-backed daily spend ceiling, plus cheap/free models — three layers of cost control, not one.

**Is it scalable?** Split the answer.

*Architecturally, yes.* All state is external (Postgres + Redis), so workers are stateless and `docker compose up --scale celery_worker=5` genuinely adds capacity. The queue decouples producer from consumer. Fan-out is already per-task, so agents can spread across machines. The quality gate keeps LLM cost sublinear in watchlist size.

*As configured, no*, and for reasons you should be able to name precisely: one worker service with default concurrency, one slot permanently consumed by the infinite `consume_queue` loop, so effective parallelism is (cores − 1); a single-process Beat with no lock, so running two would double-schedule everything; SSE with no replay, so scaling the API behind a load balancer works only because every instance subscribes to the same channel — but any event during a client gap is lost; and `/api/v1/opportunities` ranks by conviction with no time window or pagination cursor, which degrades as rows accumulate.

### Genuine limitations, and how to fix each


| #   | Limitation                                                                                                                                                                                                                                                                                                                                 | Evidence                                                   | How I'd improve it                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | **The pipeline cannot complete.** `calculate_call_cost` raises `KeyError` for every configured model                                                                                                                                                                                                                                       | `spend_tracker.py:26,64` vs `analyse_opportunity.py:49-57` | Add `deepseek-reasoner` and the Qwen slug to `COST_PER_MTOK`, and make the function return `0.0` with a warning for unknown models instead of raising. Cost accounting must never be able to fail a successful inference. Then add a unit test asserting every model in `PERSONA_MODEL_MAP` is priceable — that test is 4 lines and would have caught this                                                                                                                               |
| 2   | **Zero tests.** No test files, no `pytest`, no CI                                                                                                                                                                                                                                                                                          | `git ls-files`                                             | Start where the risk is: pure functions with no I/O. `compute_composite_score`, `passes_gate`, `aggregate_committee`, `make_cio_decision`, `evaluate_asymmetric`, `compute_variance_score`, and `DataPartitioner` are all deterministic and need no mocks. That covers the entire decision engine in one afternoon. Then a contract test that every persona's documented JSON block validates against `AgentVerdict`, and a GitHub Actions workflow running `pytest` + `tsc -b --noEmit` |
| 3   | **All-or-nothing fan-in.** One failed agent strands the opportunity forever — no timeout, no quorum, no dead-letter                                                                                                                                                                                                                        | `analyse_opportunity.py:223`                               | Add a quorum rule (proceed at ≥5 of 7 with the missing personas recorded as absent) plus a `countdown`-scheduled reaper task that fires the committee on whatever verdicts exist after N minutes. Log stranded ids to a dead-letter list                                                                                                                                                                                                                                                 |
| 4   | **No timeouts anywhere.** No `task_time_limit`, no LLM client timeout                                                                                                                                                                                                                                                                      | `celery_app.py`, `wrapper.py`                              | Set `task_soft_time_limit`/`task_time_limit` in the Celery config and pass `timeout=` to `AsyncOpenAI`. Two lines; prevents one hung call from stalling a low-concurrency worker                                                                                                                                                                                                                                                                                                         |
| 5   | **Effective parallelism is (cores − 1).** `consume_queue` occupies a slot permanently                                                                                                                                                                                                                                                      | `celery_app.py:62`, compose worker command                 | Move the consumer to its own queue and worker (`--queues=consumer --concurrency=1`) and give the agent worker `--queues=default --concurrency=8`. Or replace the BLPOP loop with a Beat-scheduled drain task                                                                                                                                                                                                                                                                             |
| 6   | **LLM hallucination is unconstrained.** Rationales, `key_metrics_used`, and `upside_scenario` are free text; nothing checks a cited number against the data actually supplied                                                                                                                                                              | `schemas.py:27-31`                                         | Post-hoc grounding: validate that figures in `key_metrics_used` appear in the partitioned context, and flag verdicts that cite data types the persona wasn't given. A persona referencing a P/E it never received is a detectable prompt-adherence failure                                                                                                                                                                                                                               |
| 7   | **Confidence scores are uncalibrated.** Self-reported by the LLM and never compared to outcomes; they drive both allocation and risk rating                                                                                                                                                                                                | `cio.py:48-79`                                             | Persist a forward-return snapshot per decision and build a calibration curve of confidence vs realised outcome. Until that exists, conviction is a consistency measure, not a probability — and the UI should say so                                                                                                                                                                                                                                                                     |
| 8   | **Recommendations are financially unvalidated.** No backtest, no paper trading, no benchmark anywhere in the repo                                                                                                                                                                                                                          | repo-wide                                                  | Backtest the decision engine over historical windows before trusting any allocation number. Add a prominent "not investment advice" disclaimer to the UI                                                                                                                                                                                                                                                                                                                                 |
| 9   | **Stale data presented as current.** yfinance daily closes, plus a 30-min Redis TTL, plus a 15-min refresh                                                                                                                                                                                                                                 | `macro_connector.py:28-36`                                 | Surface `fetched_at` (already captured) in the UI, and add a staleness badge when a snapshot exceeds the TTL. Cheap, and it makes an honest limitation visible rather than hidden                                                                                                                                                                                                                                                                                                        |
| 10  | **Prompt injection via ingested news.** Headlines and summaries from Yahoo go straight into system prompts as interpolated JSON, unescaped and untrusted                                                                                                                                                                                   | `loader.py:70`                                             | Move untrusted content out of the system prompt into a user message with explicit delimiters and a "treat as data, never as instructions" preamble; strip control sequences and cap length. Today a crafted headline is a viable injection vector into the Soros, Dalio, and Munger agents                                                                                                                                                                                               |
| 11  | **No authentication and no CORS policy.** Every endpoint is open; `POST /pipeline/run` triggers real spend                                                                                                                                                                                                                                 | `main.py`                                                  | Fine for localhost, unacceptable for anything else. Add an API-key dependency on the write endpoint and explicit `CORSMiddleware` before exposing it                                                                                                                                                                                                                                                                                                                                     |
| 12  | **Budget ceiling resets on Redis restart.** `llm:spend:{date}` is in an unpersisted Redis                                                                                                                                                                                                                                                  | compose `redis` has no volume                              | Add an AOF volume to Redis, or mirror the daily total to Postgres. Also make the pre-flight estimate model-aware — `_PREFLIGHT_ESTIMATE_USD = 0.005` is a single constant for all providers                                                                                                                                                                                                                                                                                              |
| 13  | **Silent data-provider failures.** Per-ticker errors are collected and the task still reports success, so detectors quietly run on stale data                                                                                                                                                                                              | `ingest_price.py:59`                                       | Fail the task when the error rate exceeds a threshold, and expose per-table freshness on `/pipeline/status` so the dashboard can show a degraded state                                                                                                                                                                                                                                                                                                                                   |
| 14  | `sector_momentum` **is silently disabled.** `SECTOR_MAP` defaults to `{}`, so the detector always returns `None` with no warning                                                                                                                                                                                                           | `sector_momentum.py:15,58`                                 | Log a warning at import when `SECTOR_MAP` is empty, and ship a default sector mapping for the watchlist. One of five detectors is dark by default                                                                                                                                                                                                                                                                                                                                        |
| 15  | `max_tokens=1024` **on a reasoning model.** Reasoning tokens share the budget, so long deliberation truncates the JSON and fails parsing                                                                                                                                                                                                   | `wrapper.py:109`                                           | Raise the cap, and add a repair path: on `JSONDecodeError`, re-ask once with the parse error appended, before consuming a Celery retry                                                                                                                                                                                                                                                                                                                                                   |
| 16  | `session.merge` **on** `(timestamp, ticker)` **keys can silently drop rows.** Two insider trades or two news items sharing a timestamp overwrite each other                                                                                                                                                                                | `db/models.py:54-90`                                       | Add `insider_name` / a headline hash to those primary keys                                                                                                                                                                                                                                                                                                                                                                                                                               |
| 17  | **Meaningful dead code.** `demo.py` (213 lines, unregistered), `fmp.py`, `massive.py`, `llm_call`, `llm_call_with_persona`, `partition_for_persona`, `_make_strict_schema`, `SpendTracker`'s four sync methods, `/api/v1/signals` (no consumer), `flower` in requirements with no service, `nest_asyncio` imported but not in requirements | see §2, §7                                                 | Delete or quarantine. `demo.py` is the important one: it fabricates verdicts with `random` and writes them to the same tables as real results, distinguished only by `source='demo'`. Leaving a fake-data generator one `include_router` line away from live is a real hazard                                                                                                                                                                                                            |




---


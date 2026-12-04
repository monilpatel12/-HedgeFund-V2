# Phase 4 prompts: Four personas and committee logic

Goal: 4 personas (Buffett, Cohen, Soros, Ackman), each provably seeing only its own data slice, and committee math that is correct for 4 votes.

Suggested location: `docs/phases/phase-04-prompts.md`

## How to run

1. Branch: `phase-4-four-personas` (already created).
2. One prompt per session (or `/clear` between prompts). Claude Code commits after each.
3. Paste me the reports from 4.1, 4.2 and 4.5. 4.1 decides how 4.2 is done.
4. Push and merge after 4.5.

---

## Prompt 4.1: Diagnostic, what does each persona really see?

```text
Phase 4, prompt 4.1 of 5: diagnostic only. Do NOT change any behavior under backend/app.

Background: earlier reviews found that partition_for_persona filters nothing on real snapshots and may not be called in the production path at all.

1. Trace the real path from analyse_opportunity to the text sent to each persona's LLM call. Name every function that builds or filters persona input, with file and line.
2. Write a test (tests/unit/agents/test_persona_input_trace.py) that builds a realistic snapshot with the factories, runs the real prompt-building path with a fake LLM, and captures the exact prompt each persona would get. Record what is present today (for example, whether Buffett's prompt contains news). Mark wrong behavior with # NOTE: comments.
3. List every top-level key in a real snapshot and, for each persona, whether it reaches that persona today.

Acceptance: pytest -q passes.
Commit: "Phase 4.1: persona input diagnostic". Do not push.
Report: the call path, the key-by-persona table, and your recommendation for where the allowlist filter should live. Stop there.
```

---

## Prompt 4.2: Allowlist data slices, wired into the real path

```text
Phase 4, prompt 4.2 of 5: per-persona allowlist. Read the 4.1 report in the commit message or docs first.

Data slices (map each to the real snapshot keys found in 4.1; if a slice has no matching key, say so, do not invent data):
- Buffett: fundamentals, valuation, balance sheet, long-term price history. No news, no intraday, no signals.
- Cohen: recent price and volume, detected signals, news catalysts, insider trades. No long-term fundamentals.
- Soros: macro data, sector momentum, price trend, market-level news. No company balance sheet.
- Ackman: fundamentals, valuation, news catalysts, insider trades.

1. Define the slices in one place (one module, keyed by persona id). Replace the denylist partitioner with an allowlist: unknown keys, including composite_score, reach no persona.
2. Call it in the real path found in 4.1, so it is impossible to build a persona prompt without it.
3. Flip the 4.1 trace test: Buffett's prompt has no news, Cohen's has no balance sheet, an unknown key reaches nobody. Keep the 7 current personas working in this prompt: give the 3 being removed (dalio, munger, druckenmiller) a temporary slice and mark them TODO 4.3.

Acceptance: pytest -q and ruff check . pass.
Commit: "Phase 4.2: allowlist persona data slices". Do not push.
Report: the final key-to-persona table, keys no persona receives, files changed, anything noticed but not touched.
```

---

## Prompt 4.3: Cut from 7 personas to 4

```text
Phase 4, prompt 4.3 of 5: remove dalio, munger and druckenmiller. Keep buffett, cohen, soros, ackman.

1. Remove their prompt files, slices, regime weights, config entries, and any other reference (rg -i for each name). Do not touch docs/archive.
2. The persona list comes from one config source. PERSONA_MIN_QUORUM default becomes 3 (majority of 4). Update the fan-in to the new count.
3. Persona prompts: each of the 4 keeps a version header; bump the version. Do not rewrite the prompts beyond removing references to removed personas.
4. Tests: update tests/unit/analysis/test_committee_persona_set.py and every test that assumed 7. Add a test that the configured set is exactly these 4.
5. Docs: PROJECT_CONTEXT.md and AGENTS.md describe 4 personas; mark the persona-cut item done.

Acceptance: pytest -q and ruff check . pass; rg finds no removed persona name outside docs/archive and the backlog.
Commit: "Phase 4.3: four personas". Do not push.
Report: files changed, anything noticed but not touched.
```

---

## Prompt 4.4: Committee math for 4 votes

```text
Phase 4, prompt 4.4 of 5: fix the committee math. Stay in backend/app/analysis, config and tests. Flip each matching # NOTE: test.

1. Consensus: a majority of the verdicts received (not a fixed 4). Define what happens with no majority (for example 2 vs 2) and document it.
2. Conviction is direction-aware: a committee that agrees on PASS must not produce MONITOR.
3. Asymmetric flag: redefine for 4 votes; thresholds come from config.
4. Ties for second place are broken by a documented rule, not dict order.
5. Chaos keywords match whole words only ("war" must not match "software").
6. Tier edges: no round-half-to-even surprises; use explicit comparisons and test the exact edges.
7. Variance: committees with 0 or 1 verdicts are not flagged as "converged sycophantically".

Each fix gets edge-case tests: unanimous, 3-1, 2-2, partial (3 of 4), and exact thresholds.

Acceptance: pytest -q and ruff check . pass.
Commit: "Phase 4.4: committee math for four votes". Do not push.
Report: the rule chosen for each item, files changed, anything noticed but not touched.
```

---

## Prompt 4.5: CIO cleanup and a real run

```text
Phase 4, prompt 4.5 of 5 (last). Do not run docker yourself: give me commands and wait for my output.

1. CIO risk cutoffs (8, 15, 25) move to config. Remove the dead StatisticsError branch in cio.py.
2. Chaos regime never triggers in practice. If no current data source can trigger it, remove it and its tests, and add a backlog line under Phase 9 to reconsider it with intraday and macro data. If it can, wire it and test it. Explain which.
3. Do NOT change the INVEST verdict or suggested_allocation_pct yet; that is Phase 12.
4. Give me the commands to rebuild and run one ticker end to end, and the log lines to paste back.
5. Docs: mark Phase 4 [DONE] in PROJECT_CONTEXT.md section 13 and the backlog; AGENTS.md section 9 says Phase 5.

Acceptance: one real run with 4 personas succeeds; pytest -q and ruff check . pass.
Commit: "Phase 4.5: CIO cleanup and real run". Do not push.
Report: chaos decision, the run result (verdict, time, which model served each persona), files changed, anything noticed but not touched.
```

---

## Phase 4 done checklist

- [ ] A test proves each persona sees only its slice, through the real path
- [ ] Exactly 4 personas; no leftover references
- [ ] Committee math tested at 4-0, 3-1, 2-2 and partial
- [ ] One real run green; CI green; merged

Next: Phase 5 (ticker model).

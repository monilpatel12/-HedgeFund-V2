# CLAUDE.md

@AGENTS.md

Read `PROJECT_CONTEXT.md` only when a task needs architecture or roadmap detail. Do not load it by default.

## Working rules for Claude Code

- One prompt is one scope. Do only what the prompt says. List unrelated findings at the end instead of fixing them.
- Never open, print or copy `.env` or any API key. Keys live only in `.env`, which is git-ignored.
- Run `cd backend && pytest -q` and `ruff check .` before reporting a task done.
- Commit only when the prompt says to, on the current phase branch. Never push to main.
- If the code differs from what a prompt describes, stop and ask.
- Finish with: files changed, commands and results, anything noticed but not touched.

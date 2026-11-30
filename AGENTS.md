# Project: Real Estate WhatsApp Lead Agent

Full spec: `docs/SPEC.md`. Read only the sections the current milestone needs.

## Workflow
- One milestone per session. Never start the next milestone unprompted.
- Use the knowledge graph (`graphify-out/`) to find code instead of reading many files.
- Keep diffs minimal. No new dependencies beyond the spec without asking.
- Finish each milestone with: `uv run pytest -q` passing, README "Status" updated, and a report of 15 lines or fewer (what changed, how to verify).

## Environment
- Windows, PowerShell. Use `uv` for everything (`uv add`, `uv run`).
- Use the installed system Python 3.12 (`uv venv --python 3.12`). Never download a uv-managed Python.
- Run the server with a single worker: `uv run uvicorn app.main:app --port 8000`.
- Prefer quiet command output (`-q`). Ask before destructive commands.

## Code rules
- Secrets only in `.env` (never commit, log or print them). Keep `.env.example` in sync with empty values.
- Each module starts with a 2–3 line docstring explaining its role. Comment the why of non-obvious logic. The owner is learning, so keep code readable over clever.
- Async I/O throughout (httpx, aiosqlite). No network calls in tests; use respx and fake chat models.
- `DRY_RUN=true` must never contact Gupshup or SMTP.


## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

When the user types `/graphify`, use the installed graphify skill or instructions before doing anything else.

Rules:
- When graphify-out/graph.json exists, run `graphify query "<question>"` before your first grep, search or source-file read for a codebase question, and put this rule in every subagent prompt that explores code. Read raw files only for lines the graph or an earlier read already located. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. When the answer is under a Markdown heading, `graphify section "<heading>"` prints that section's text, so the .md need not be opened. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- Dirty graphify-out/ files are expected after hooks or incremental updates; dirty graph files are not a reason to skip graphify. Only skip graphify if the task is about stale or incorrect graph output, or the user explicitly says not to use it.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).
- A committed graphify-out/graph.json is rewritten whole on every build, so a large diff to it in a pull request is expected. Do not flag it as churn or suggest skipping the graph rebuild or its hooks.

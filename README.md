# Real Estate WhatsApp Lead Agent

## Status

M2 batches inbound messages by phone and echoes the merged text. SQLite stores leads,
consent, handoffs, message IDs, and reply history. The pipeline applies rate limits,
adds a first-contact privacy notice, and responds to unsupported media with a text-only notice.
Users can send `STOP`, `START`, or `DELETE MY DATA` as standalone messages.

## Run locally

Use the installed Python 3.12 and copy `.env.example` to `.env` if needed.
Set a random `WEBHOOK_TOKEN` and `ADMIN_TOKEN` in `.env` and keep
`DRY_RUN=true` to record replies locally.
From the repository root, `uv run` installs the local project in the virtual environment.

```powershell
uv venv --python 3.12
uv run uvicorn app.main:app --port 8000
```

In another terminal:

```powershell
uv run python scripts/simulate.py --phone 15550100100 --name "Sample Lead" "Hello **there**" "I am looking for an apartment" "My budget is 8000000"
uv run pytest -q
```

The three messages produce one reply with the default debounce settings. The simulator
prints replies from `data/dry_run_outbox.jsonl`. Use `--chat` for an interactive session.

The admin routes require the `X-Admin-Token` header. Use `GET /admin/leads` or
`GET /admin/leads/{phone}` to view leads. Use `POST /admin/handoff/{phone}/start` to
pause automated replies for `HANDOFF_HOURS`, or `POST /admin/handoff/{phone}/release` to
resume them. The start endpoint accepts an optional JSON `reason`.

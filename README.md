# Real Estate WhatsApp Lead Agent

## Status

M1 implements the Gupshup webhook, SQLite deduplication, WhatsApp formatting,
outbound delivery, and a local simulator. The webhook echoes formatted text
and responds to unsupported message types with a text-only notice.

## Run locally

Use the installed Python 3.12 and copy `.env.example` to `.env` if needed.
Set a random `WEBHOOK_TOKEN` and `ADMIN_TOKEN` in `.env` and keep
`DRY_RUN=true` to record replies locally.

```powershell
uv venv --python 3.12
uv run uvicorn app.main:app --port 8000
```

In another terminal:

```powershell
uv run python -m scripts.simulate --phone 15550100100 --name "Sample Lead" "Hello **there**"
uv run pytest -q
```

The simulator prints the reply and the server saves it to
`data/dry_run_outbox.jsonl`. Use `--chat` for an interactive session.

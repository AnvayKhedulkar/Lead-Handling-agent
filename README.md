# Real Estate WhatsApp Lead Agent

## Status

M3 runs a LangGraph agent on each batch of WhatsApp messages. It qualifies leads,
looks up project facts in the fictional `data/listings.json` catalog, and saves
conversation context in SQLite by phone. The sales handoff tool logs requests locally.
Model failures send the standard apology reply.

## Run locally

Use the installed Python 3.12 and copy `.env.example` to `.env` if needed.
Set `OPENROUTER_API_KEY`, `BUSINESS_NAME`, and random `WEBHOOK_TOKEN` and
`ADMIN_TOKEN` values in `.env`. Keep `DRY_RUN=true` to record WhatsApp replies
locally. The agent still calls the configured language model.
From the repository root, `uv run` installs the local project in the virtual environment.

```powershell
uv venv --python 3.12
uv run uvicorn app.main:app --port 8000
```

In another terminal:

```powershell
uv run python scripts/simulate.py --phone 15550100100 --name "Sample Lead" "Hello" "I am looking for a 2 BHK in North Garden" "My budget is 75 lakh"
uv run pytest -q
```

The three messages produce one reply with the default debounce settings. The simulator
prints replies from `data/dry_run_outbox.jsonl`. Use `--chat` for an interactive session.
Restart the server and use the same phone to check that the agent remembers your
requirements. Send `DELETE MY DATA` to erase the lead and its conversation history.

The admin routes require the `X-Admin-Token` header. Use `GET /admin/leads` or
`GET /admin/leads/{phone}` to view leads. Use `POST /admin/handoff/{phone}/start` to
pause automated replies for `HANDOFF_HOURS`, or `POST /admin/handoff/{phone}/release` to
resume them. The start endpoint accepts an optional JSON `reason`.

# Real Estate WhatsApp Lead Agent

## Status

M4 qualifies leads from the fictional `data/listings.json` catalog and routes
agreed site visit requests and requested callbacks to the owner. The owner can
receive alerts by email, WhatsApp, or both. The bot acknowledges each request and
pauses automated replies until the handoff expires or is released. Existing lead
databases gain the owner handoff fields on startup.

## Run locally

Use the installed Python 3.12 and copy `.env.example` to `.env` if needed.
Set `OPENROUTER_API_KEY`, `BUSINESS_NAME`, `OWNER_NAME`, and random `WEBHOOK_TOKEN`
and `ADMIN_TOKEN` values in `.env`. Keep `DRY_RUN=true` to record WhatsApp replies
and owner alerts locally. The agent still calls the configured language model.
From the repository root, `uv run` installs the local project in the virtual environment.

```powershell
uv venv --python 3.12 --no-python-downloads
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

## Owner alerts and Gupshup setup

- Set `ALERT_CHANNELS=email`, `whatsapp`, or `email,whatsapp`. For email, set
  `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER` (the sender address), `SMTP_PASSWORD`, and
  `ALERT_EMAIL_TO`. Port 587 uses STARTTLS and port 465 uses implicit TLS.
- For WhatsApp, set `GUPSHUP_API_KEY`, `GUPSHUP_APP_NAME`, and `GUPSHUP_SOURCE_NUMBER`.
  Set `OWNER_NUMBERS` to a comma-separated list of owner numbers including country
  codes, and set `OWNER_ALERT_TEMPLATE_ID` to the approved template ID. Suggested
  template text for approval

  ```text
  {{1}} from {{2}} ({{3}}). Project: {{4}}. Preferred: {{5}}. Notes: {{6}}
  ```

- Open the app's **Overview → Webhooks** in the Gupshup dashboard and add
  `https://<public-host>/webhook/gupshup?token=<WEBHOOK_TOKEN>` as the callback URL
  for inbound v2 messages. [Gupshup callback setup](https://docs.gupshup.io/docs/set-webhookcallback-url)
- For local testing, start the server and run
  `cloudflared tunnel --url http://localhost:8000` in another terminal. Use the
  temporary `trycloudflare.com` host printed by the command in the callback URL.
  [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)

In dry run, try a site visit in the simulator and agree after the bot reads back
the project, day, and time window. Check `data/dry_run_outbox.jsonl` for the
customer `text` and the enabled owner alert entries (`email` or `template`).
Successful delivery on any channel starts the lead's `HANDOFF_HOURS` alert window.
If every channel fails, the app retries in the background after 1, 5, and 15 minutes,
each measured from the preceding failed attempt. Pending retries resume after restart.
`/admin/leads` shows `alert_status` as `pending`, `sent`, or `failed`. A null status
means no delivery status has been recorded. The app logs an error after the last failure.

## Deploy

Run `uv run uvicorn app.main:app --host 0.0.0.0 --port 8000` with one worker and one
app instance so the in-memory debounce and per-phone locks work. Serve the callback
over public HTTPS. Mount persistent storage at `data/` for the lead and checkpoint
databases. If that volume hides the bundled catalog, copy `data/listings.json` into
it at deployment, or point `DATA_DIR` to a separate persistent mount and keep the
catalog in the app checkout. Set `DRY_RUN=false` when you are ready for live delivery.

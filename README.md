# Real Estate WhatsApp Lead Agent

## Status

M5b connects directly to the Meta WhatsApp Cloud API for incoming messages and
outbound text, brochures, and owner alert templates.

M6 supports an editable Excel inventory with automatic reloads, upload validation,
and a token-protected status endpoint. JSON is the default. The agent quotes
all-in prices and shares availability counts when every flat of the type has a
known status. Site-visit and callback alerts can include the wing and flat number.

## Run locally

Use the installed Python 3.12 and copy `.env.example` to `.env` if needed.
Set `OPENROUTER_API_KEY`, `BUSINESS_NAME`, `OWNER_NAME`, and a random `ADMIN_TOKEN`
in `.env`. Keep `DRY_RUN=true` to record WhatsApp replies and owner alerts locally.
The agent still calls the configured language model. For a local simulator run,
`META_APP_SECRET` can be empty. If it is set, the simulator signs its requests.
From the repository root, `uv run` installs the local project in the virtual environment.

```powershell
uv venv --python 3.12 --no-python-downloads
uv run uvicorn app.main:app --port 8000
```

In another terminal:

```powershell
uv run python scripts/simulate.py --phone 15550100100 --name "Sample Lead" "Hello" "I am looking for a 2 BHK in Sunrise Apartment" "My budget is 36 lakh"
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

## Excel inventory

Generate the client's starting workbook from the bundled JSON inventory.

```powershell
uv run python scripts/export_inventory_xlsx.py
```

The script creates `data/inventory.xlsx`. Use `--output` to export to a different
filename if a workbook already exists. Set `INVENTORY_SOURCE=excel` and
`INVENTORY_EXCEL_PATH=data/inventory.xlsx` in `.env`, then start the server.

Keep the `Projects` and `Units` sheet names and their first-row column headers.
Keep flat numbers as text to preserve leading zeros. Project list and object cells
use JSON, such as `["A", "B"]` for `wings`. Enter prices as whole rupees and use
`Available`, `Booked`, `Hold`, or `Unknown` for unit status.

Use `GET /admin/inventory/status` with the `X-Admin-Token` header to see loaded rows,
skipped rows with their Excel row numbers and reasons, and the last successful load
time. The server checks for saved changes every 30 seconds. It skips invalid rows
and keeps the previous inventory if the workbook cannot be loaded.

Use `POST /admin/inventory/upload` with the same token and a multipart field named
`file` to replace the workbook immediately. Fix any reported row errors before
retrying an upload. A rejected upload leaves the active workbook in place.

## Meta WhatsApp setup

1. In your Meta app, set up WhatsApp and copy its access token and phone number ID
   into `META_ACCESS_TOKEN` and `META_PHONE_NUMBER_ID`. Set `META_APP_SECRET` to
   the Meta app secret. The default `GRAPH_API_VERSION` is `v23.0`.
2. Set `META_VERIFY_TOKEN` to a random value. For local webhook testing, start the
   server and run `cloudflared tunnel --url http://localhost:8000` in another
   terminal. Use the public HTTPS host printed by the tunnel.
   [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)
3. In the Meta app's WhatsApp webhook settings, enter
   `https://<public-host>/webhook` as the callback URL and the same verify token
   from step 2. Verify the callback and subscribe to the `messages` field. Keep
   `META_APP_SECRET` set when exposing the webhook so incoming POSTs require a signature.
4. For an existing installation, replace the Gupshup settings and callback with
   these Meta settings and restart the app.

## Owner alerts

- Set `ALERT_CHANNELS=email`, `whatsapp`, or `email,whatsapp`. For email, set
  `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER` (the sender address), `SMTP_PASSWORD`, and
  `ALERT_EMAIL_TO`. Port 587 uses STARTTLS and port 465 uses implicit TLS.
- For WhatsApp, set `OWNER_NUMBERS` to a comma-separated list of owner numbers
  including country codes. Set `OWNER_ALERT_TEMPLATE_ID` to the approved Meta
  template **name**. The app sends the template in English (US), `en_US`. Suggested
  template text for approval

  ```text
  {{1}} from {{2}} ({{3}}). Project: {{4}}. Preferred: {{5}}. Notes: {{6}}
  ```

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
over public HTTPS. Mount persistent storage at `DATA_DIR` for the lead and
checkpoint databases. For JSON mode, place `projects.json` and `units.json` in
`DATA_DIR`. For Excel mode, put the workbook at `INVENTORY_EXCEL_PATH` and make
that path persistent so uploads survive a restart.
Set `DRY_RUN=false` when you are ready for live delivery.

## Add a brochure

1. Copy the public PDF into `data/brochures/` (under `DATA_DIR` if configured).
2. Set the project's `brochure_file` to the PDF's filename in the active inventory.
3. Set `PUBLIC_BASE_URL` in `.env` to the public HTTPS URL of the app or tunnel.
4. Restart the app and open `/files/brochures/<filename>` on that host. With
   `DRY_RUN=true`, ask for the brochure and check the `document` outbox entry.

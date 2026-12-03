# SPEC: Real Estate WhatsApp Lead Agent

A WhatsApp sales assistant for a real-estate builder or broker with no sales team: the owner handles every serious lead personally. It answers questions about the client's projects, qualifies leads (budget, location, BHK, timeline), books site-visit requests, alerts the owner only for confirmed visit or callback requests, and steps aside while the owner takes over.

Customers message the business's WhatsApp number (via Gupshup). Gupshup calls our webhook, our agent replies through Gupshup's API.

---

## 1. Stack

- Python 3.12 (system install, via `uv`), FastAPI + uvicorn (**single worker**), httpx (async)
- langgraph, langchain-openai (OpenRouter-compatible base URL), langgraph-checkpoint-sqlite (`AsyncSqliteSaver`), aiosqlite
- pydantic-settings, aiosmtplib; from M6 also openpyxl and python-multipart
- Tests: pytest, pytest-asyncio, respx (HTTP mocks), LangChain fake chat models (no network in tests)
- Check latest stable versions before adding deps. No other deps without asking.

## 2. Layout

```
app/
  main.py              FastAPI app; lifespan opens DB, checkpointer, graph, debouncer
  config.py            Settings (pydantic-settings, reads .env)
  admin.py             Admin router
  gupshup/
    inbound.py         Payload models + parse_inbound()
    outbound.py        send_text(), send_template(), send_document() (DRY_RUN aware)
    formatting.py      to_whatsapp(text)
  pipeline/
    debounce.py        Per-phone buffer, timer, lock
    handler.py         handle_message(phone, name, text): channel-agnostic entry point
    media.py           Non-text handling; transcribe_audio() stub (M7)
  agent/
    state.py           LeadState
    prompts.py         System prompt
    tools.py           search_listings, update_lead, handoff_to_owner
    graph.py           build_graph(checkpointer)
  inventory/           (M5)
    models.py          Project, Unit (pydantic)
    source.py          InventorySource protocol; JsonSource (M5), ExcelSource (M6)
    search.py          summarize_types(), find_units(), get_unit()
  store/db.py          aiosqlite schema + queries
  alerts/notify.py     notify_owner(lead)
data/projects.json     Project facts, one row per project (provided, see 4.9)
data/units.json        One row per flat, 81 for Sunrise Apartment (provided, see 4.9)
data/brochures/        Brochure PDFs, served at /files/brochures/ (M5)
scripts/simulate.py    Fake Gupshup client for local testing
tests/
```

## 3. Message flow

```
Gupshup ──POST /webhook/gupshup?token=──▶ webhook
  ├─ bad token → 403
  ├─ not type "message" → log, 200, ignore
  ├─ duplicate payload.id → 200, ignore
  └─ 200 OK immediately; enqueue to debouncer (background)
debouncer (per phone, DEBOUNCE_SECONDS after last msg, max MAX_DEBOUNCE_SECONDS)
  └─ under per-phone lock: merge texts with "\n" → handle_message()
handle_message
  1. STOP / START / DELETE MY DATA commands
  2. opted-out → ignore
  3. handoff active & not expired → ignore (log); expired → clear flag
  4. rate limit (MAX_REPLIES_PER_HOUR) → ignore if exceeded
  5. first contact → create lead row; prepend privacy notice to reply
  6. invoke graph (thread_id = phone) → final AI text
  7. to_whatsapp() → send_text()
  8. on error: log, send one short apology
```

Messages arriving while a run is in progress are buffered and processed in the next run (never in parallel for the same phone).

## 4. Components

### 4.1 Inbound (Gupshup v2)
- Route: `POST /webhook/gupshup?token=<WEBHOOK_TOKEN>`. Also accept `GET` (return 200) for URL validation.
- Return 200 for any request with a valid token, including unparseable bodies (log them). 403 only for a bad token.
- Fields: `type == "message"`; `payload.id`; `payload.type`; `payload.sender.phone`; `payload.sender.name`.
- Text: `payload.type == "text"` → `payload.payload.text`. `button_reply` / `list_reply` → `payload.payload.title`.
- Other types (`audio`, `image`, `video`, `file`, `location`, `contact`, ...) → `media.py`: reply politely that only text is supported for now (respecting opt-out/handoff). `audio` calls `transcribe_audio(url)`, which returns `None` until M7.
- Ignore `message-event`, `user-event`, `billing-event`, `system-event`.

### 4.2 Outbound
- `send_text(phone, text)`: `POST GUPSHUP_API_URL` (default `https://api.gupshup.io/wa/api/v1/msg`), form-urlencoded: `channel=whatsapp`, `source`, `destination`, `src.name`, `message=json.dumps({"type":"text","text":...})`; header `apikey`.
- `send_template(phone, template_id, params)`: `POST GUPSHUP_TEMPLATE_API_URL` (default `https://api.gupshup.io/wa/api/v1/template/msg`), `template=json.dumps({"id":..., "params":[...]})`.
- `send_document(phone, url, filename, caption=None)` (M5): same endpoint as `send_text`, with `message=json.dumps({"type":"file","url":url,"filename":filename})` (plus `"caption"` if given). Only valid inside the 24-hour window after the customer's last message. This format comes from third-party docs, so keep it in this one function with a comment to verify it against Gupshup's docs in the sandbox.
- Brochures are served by the app itself: mount `data/brochures/` read-only at `/files/brochures` (StaticFiles; nothing else under `data/` may be reachable). Document URL = `PUBLIC_BASE_URL` + `/files/brochures/<file>`.
- Retry twice on timeout/5xx with backoff. Split text over 4000 chars.
- `DRY_RUN=true`: don't call Gupshup; log and append `{"to","text"|"template"|"document","at"}` to `data/dry_run_outbox.jsonl`.

### 4.3 Formatting (`to_whatsapp`)
`**x**`→`*x*`; `# Heading`→`*Heading*`; tables → `- ` bullet lines; strip code fences; collapse 3+ newlines to 2; trim.

### 4.4 Database (`data/app.sqlite`)
- `leads(phone PK, name, intent, budget, preferred_location, property_type, listing_id, timeline, purpose, summary, visit_listing_id, visit_date, visit_time, handoff_reason, alerted_at, created_at, updated_at)`
- `handoff(phone PK, active INT, until TEXT, reason, updated_at)`
- M5 adds `leads.wing` and `leads.flat_no` (migrate the existing table) and a table `sent_documents(phone, project_id, doc, at)`.
- `processed_messages(msg_id PK, received_at)`: prune rows older than 7 days on startup
- `optouts(phone PK, at)`
- `reply_log(phone, at)`: for the rate limit; prune older than 1 day
- Checkpoints live separately in `data/checkpoints.sqlite` (`AsyncSqliteSaver`).

### 4.5 Commands (case-insensitive, whole message)
- `STOP`: add opt-out, confirm.
- `START`: remove opt-out, confirm.
- `DELETE MY DATA`: delete the lead row, handoff row and that thread's checkpoints, then confirm.

Privacy notice (first reply only, one line): we store your chat and requirements to help with your property search; reply STOP to opt out or DELETE MY DATA to erase.

### 4.6 Agent
- `LeadState` = `MessagesState` + `phone`, `customer_name`, `intent` (`Unknown|Low|Probable|Interested`, default `Unknown`), `budget`, `preferred_location`, `property_type`, `listing_id`, `timeline`, `purpose`, `visit_listing_id`, `visit_date`, `visit_time`, `wing`, `flat_no`, `handed_off` (bool).
- Graph: `agent` node (LLM with bound tools) ⇄ `ToolNode`; route to END when there are no tool calls; END right after a successful `handoff_to_owner`.
- Model: `ChatOpenAI(base_url=LLM_BASE_URL, api_key=OPENROUTER_API_KEY, model=LLM_MODEL, temperature=0.3)`.
- Tools update state by returning `Command(update=...)` (with `InjectedToolCallId`), and also upsert the `leads` table.

Tools:
- `search_listings(bhk?, max_budget_lakh?, wing?, query?)` (M5): searches the inventory (4.9) and returns compact text (about 250 tokens at most): a one-line project header (name, builder, locality/possession or "not available"), then up to 6 unit types, cheapest first, grouped by `type_id`: wing, BHK, area, number of flats, flat-number ranges, base price, all-in total in lakh (e.g. "₹34.11 lakh"), and status counts. `max_budget_lakh` compares with the all-in `total`. If nothing matches, return the cheapest type and its total so the bot can explain. The only source of project facts.
- `get_unit(wing, flat_no)` (M5): one flat's full price breakup (base price, GST, light and water, legal, maintenance, total, area, flat number, status). The registration and stamp duty line must read "price sheet shows ₹0; {OWNER_NAME} will confirm". If status is `unknown`, add "availability is confirmed by {OWNER_NAME}". Unknown flat → "not in the price sheet".
- `send_brochure(project_id)` (M5): looks up `brochure_file` in `projects.json`, sends it with `send_document` (filename "<project_name> brochure.pdf", short caption) and records it in `sent_documents`. Returns a short status string. If `brochure_file` is null or the file is missing → "brochure not available" (send nothing). If already sent to this phone for this project within 24 hours → "already sent" (send nothing). If the send fails → error string so the bot offers the details in chat instead.
- `update_lead(intent?, budget?, preferred_location?, property_type?, listing_id?, timeline?, purpose?, name?, visit_listing_id?, visit_date?, visit_time?, wing?, flat_no?)`: saves what the customer revealed.
- `handoff_to_owner(reason: "site_visit" | "callback", summary)`: the only way a conversation reaches the owner. Validates before acting and returns an error string (so the model asks for what's missing) if:
  - `reason == "site_visit"` and `visit_listing_id`, `visit_date` or `visit_time` is missing in state, or `visit_listing_id` isn't a project id in the inventory;
  - budget and property type are both unknown.
  On success: upserts the lead (`summary`, `handoff_reason`, `alerted_at`), calls `notify_owner` (skip if already alerted for this lead within `HANDOFF_HOURS`), sets handoff active until now + `HANDOFF_HOURS`, sets `handed_off`. Returns text telling the customer `{OWNER_NAME}` will contact them on this number to confirm.

Intent rules (put in the prompt):
- **Low**: browsing, no budget/timeline, timeline over 6 months, or price curiosity only.
- **Probable**: at least 2 of budget/location/BHK/timeline shared and timeline ≤ 6 months, or detailed questions about one listing.
- **Interested**: wants to see a property, asks for final price or booking, or timeline ≤ 3 months with budget matching a listing.

Actions (no sales team; only the owner):
- **Low / Probable**: keep helping and qualifying. No alert; the lead is visible via `/admin/leads`.
- **Interested**: invite them to a site visit. Collect project, preferred day and time window, then repeat the details back and get an explicit yes. Only then call `handoff_to_owner(reason="site_visit")`.
- **Asks to talk to the owner / for a call**: first offer a site visit. If they still want a call, collect budget or property type if missing, then `handoff_to_owner(reason="callback")`.
- Never tell the customer a visit is "confirmed"; say it is requested and `{OWNER_NAME}` will confirm.

System prompt rules:
- Assistant for `{BUSINESS_NAME}`; only discuss its projects and buying with it (no general chit-chat, per WhatsApp policy).
- Never invent projects, prices, availability or RERA details; use `search_listings`. If unsure, offer a site visit or a call with `{OWNER_NAME}`.
- Ask one question at a time; collect requirements naturally; call `update_lead` whenever something new is learned.
- Reply in the customer's language and script (English, Hindi, Marathi, Hinglish).
- Short replies (usually under 60 words); WhatsApp formatting (`*bold*`, `- ` bullets, no tables or headers).
- No legal, loan or discount promises; refer those to `{OWNER_NAME}`.

Pricing, availability and brochure rules (M5; put in the prompt):
- Quote only numbers returned by the tools. Give the all-in total in lakh and say it is "as per the price sheet"; give the breakup only on request.
- Never say registration or stamp duty is free or included; say `{OWNER_NAME}` will confirm it.
- Say a flat is available only when its status is `available`. When status is `unknown`, say `{OWNER_NAME}` confirms availability; never say "sold out" either. Never offer `booked` or `hold` flats.
- No discounts, negotiation, tax-rate or loan claims. Say the area is "as per the price sheet" (never "carpet" or "built-up"). Refer to "flat 302 in B wing", never to "the Nth floor".
- Do not share phone numbers from `contact_numbers`; offer a site visit or a callback request instead.
- Brochure: call `send_brochure` when intent is `Interested` or the customer asks for it, at most once per project; then keep moving toward the site visit.

### 4.7 Alerts (`notify_owner`)
- `ALERT_CHANNELS` (comma list): `email`, `whatsapp`. Default `email`.
- Email: SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO`). Subject: `Site visit request: {name} ({phone})` or `Callback request: {name} ({phone})`. Body: all lead fields + summary.
- WhatsApp: `send_template` to each of `OWNER_NUMBERS`, template `OWNER_ALERT_TEMPLATE_ID`, params `[reason label, name, phone, project or "-", preferred day/time or "-", summary≤500 chars]`.
- One channel failing must not block the others; log failures. Respect `DRY_RUN` (email is logged to the outbox too).

### 4.8 Admin (header `X-Admin-Token: ADMIN_TOKEN`)
- `GET /health` (no auth)
- `GET /admin/leads`, `GET /admin/leads/{phone}`
- `POST /admin/handoff/{phone}/start`, `POST /admin/handoff/{phone}/release`

### 4.9 Inventory (`data/projects.json`, `data/units.json`)
Both files are provided in the repo (generated from the client's price sheet). Do not change their numbers.
- `projects.json`: list of projects: `id`, `project_name`, `builder`, `wings[]`, `locality`, `city`, `status`, `possession`, `rera_id`, `amenities[]`, `highlights`, `brochure_file`, `contact_numbers[]`, `price_sheet{}`, `unconfirmed[]`. `null` or empty means unknown: the agent says `{OWNER_NAME}` will share that detail and never guesses.
- `units.json`: one row per flat: `project_id`, `wing`, `flat_no` (string), `floor` (leading digits of the flat number), `bhk`, `type_id`, `tag`, `area_sqft`, `base_price`, `gst`, `light_water`, `legal`, `maintenance`, `reg_stamp`, `total`, `status` (`available|booked|hold|unknown`; all `unknown` for now). Key: (`wing`, `flat_no`). Whole rupees. On load, check `total == base_price + gst + light_water + legal + maintenance + reg_stamp` and key uniqueness; refuse to start with a clear error if invalid.
- All access goes through `InventorySource.load() -> Inventory` (projects + units). M5 implements `JsonSource` (reads `DATA_DIR`); M6 adds `ExcelSource`. No other code reads the files directly.
- Never put all units into a prompt or tool output; tools return compact summaries.

### 4.10 Simulator (`scripts/simulate.py`)
- `--phone`, `--name`, then messages as args (sent 0.5 s apart) or `--chat` for an interactive loop.
- Posts v2 payloads to `http://localhost:8000/webhook/gupshup?token=...` (token read from `.env`).
- In DRY_RUN, prints replies for that phone by watching `data/dry_run_outbox.jsonl`.

## 5. Config (`.env`, plus `.env.example` with empty secrets)

`OPENROUTER_API_KEY`, `LLM_BASE_URL=https://openrouter.ai/api/v1`, `LLM_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free`, `BUSINESS_NAME`, `OWNER_NAME`, `GUPSHUP_API_KEY`, `GUPSHUP_APP_NAME`, `GUPSHUP_SOURCE_NUMBER`, `GUPSHUP_API_URL`, `GUPSHUP_TEMPLATE_API_URL`, `WEBHOOK_TOKEN`, `ADMIN_TOKEN`, `DRY_RUN=true`, `DEBOUNCE_SECONDS=3`, `MAX_DEBOUNCE_SECONDS=10`, `HANDOFF_HOURS=48`, `MAX_REPLIES_PER_HOUR=30`, `ALERT_CHANNELS=email`, `OWNER_NUMBERS`, `OWNER_ALERT_TEMPLATE_ID`, `SMTP_HOST`, `SMTP_PORT=587`, `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO`, `DATA_DIR=data`, `LOG_LEVEL=INFO`, `PUBLIC_BASE_URL` (public https URL of this server or tunnel, no trailing slash), `INVENTORY_SOURCE=json` (`json|excel`), `INVENTORY_EXCEL_PATH=data/inventory.xlsx` (M6).

Run: `uv run uvicorn app.main:app --port 8000` (never multiple workers: debounce and locks are in memory).

## 6. Milestones

Each milestone: all tests pass (`uv run pytest -q`), README "Status" updated, report ≤ 15 lines. Do not start the next milestone.

### M1: Skeleton, inbound, outbound, simulator (no AI)
`git init` and `.gitignore` (`.env`, `.venv`, `data/*.sqlite*`, `data/dry_run_outbox.jsonl`, `graphify-out/`, caches). Config, webhook (4.1, without debounce), dedup table only, outbound (4.2), formatting (4.3), simulator (4.10), `/health`. Temporary behaviour: echo the text back via `send_text`.
**Done when:** valid token → echo appears in the outbox; bad token → 403; `message-event` ignored; duplicate id ignored; formatting and parsing tests pass.

### M2: Pipeline
Database (4.4), debouncer + per-phone lock (section 3), `handle_message` steps 1–5 and 7–8 (step 6 is still an echo of the merged text), commands (4.5), media replies (4.1), admin (4.8).
**Done when:** 3 messages within 1 s produce one merged reply; active handoff → no reply; expired handoff → reply; STOP/START/DELETE work; rate limit works; privacy notice only on the first reply.

### M3: LangGraph agent
`LeadState`, prompt, `search_listings`, `update_lead`, graph with `AsyncSqliteSaver` (thread_id = phone), sample listings; wire into step 6. The handoff tool can be a stub that only logs.
**Done when:** fake-model tests cover the tool calls and state updates; with a real key, the simulator conversation asks qualifying questions, quotes only listings data, and remembers context after a server restart.

### M4: Owner handoff and alerts
Replace the M3 stub with `handoff_to_owner` and the owner-only intent actions (4.6); add the new `leads` columns (migrate the existing table); update the prompt; `notify_owner` (4.7). README: Gupshup setup (callback URL with token), suggested owner-alert template text to submit for approval ("{{1}} from {{2}} ({{3}}). Project: {{4}}. Preferred: {{5}}. Notes: {{6}}"), a cloudflared tunnel for local testing, and deployment notes (single worker, persistent disk for `data/`).
**Done when:** fake-model tests show: Probable → no alert; Interested → visit details collected, read back, and handoff only after an explicit yes; missing visit details → tool error and the bot asks; callback after a declined visit offer → callback handoff; after handoff the bot is silent and the owner is alerted once; one failing alert channel doesn't block the other; DRY_RUN covers everything.

### M5: Real inventory, pricing rules, brochure sending
1. Inventory layer (4.9): models, `InventorySource` + `JsonSource`, validation on startup, search helpers.
2. Replace `search_listings`; add `get_unit` and `send_brochure` (4.6). Move the 5 fictional sample listings and any tests that depend on them into `tests/fixtures/` (tests load a fixture inventory through a settings override); the running app uses the real files.
3. Add the pricing, availability and brochure rules to the prompt (4.6).
4. `send_document`, the `/files/brochures` mount, the `sent_documents` table (4.2, 4.4). No brochure exists yet: `brochure_file` stays `null` and `send_brochure` must degrade gracefully (the bot then offers a site visit).
5. `leads.wing` / `leads.flat_no`, the `update_lead` fields, and include wing and flat in the owner alert (email body, and the "project" WhatsApp template param).
README: how to add a brochure (copy the PDF to `data/brochures/`, set `brochure_file` in `projects.json`, set `PUBLIC_BASE_URL`).
**Done when:**
- one test loads the real data: 81 units, wings A to D, every total equals the sum of its parts, keys unique;
- `search_listings(bhk=1, max_budget_lakh=30)` returns only 1BHK types; `bhk=2, max_budget_lakh=36` returns exactly five types (A 872, A 877, A 912, C 876, C 895 sq ft); `max_budget_lakh=10` returns no match plus the cheapest type;
- `get_unit("B","302")` shows total ₹22,88,000 with the full breakup, the registration/stamp-duty line, and the availability note; `get_unit("B","999")` says it is not in the price sheet;
- `send_brochure` without a file → graceful message, nothing sent; with a test PDF in a temp folder → one DRY_RUN `document` entry with the correct URL; a second call within 24 hours → "already sent" and nothing re-sent;
- `/files/brochures/<file>` serves the PDF while `/files/units.json` and path-traversal attempts return 404;
- an owner alert for a handoff that has wing and flat includes them.

### M5b: Meta WhatsApp Cloud API (replaces Gupshup; no middleman)
Gupshup no longer offers a plain API, so talk to Meta's WhatsApp Cloud API directly. Keep the pipeline, agent, store and alerts unchanged; only the transport changes. Put it in `app/whatsapp/` (new `inbound.py`, `outbound.py`, `formatting.py` moved from `app/gupshup/`), update imports, and delete `app/gupshup/` once tests pass. Keep `MessageEvent`/`send_*` signatures so callers don't change.
- Webhook `GET /webhook`: if `hub.mode == "subscribe"` and `hub.verify_token == META_VERIFY_TOKEN`, return `hub.challenge` as plain text; else 403.
- Webhook `POST /webhook`: verify header `X-Hub-Signature-256` (`sha256=` + HMAC-SHA256 of the raw body with `META_APP_SECRET`); 403 on mismatch, skipped only when `DRY_RUN=true` and no secret is set. Return 200 immediately, process in the background as before.
- Payload: `entry[].changes[].value`: `messages[]` (`from`, `id`, `timestamp`, `type`, `text.body`) and `contacts[]` (`wa_id`, `profile.name`). Ignore `statuses[]` (log at debug). Message id → dedupe key. Use `contacts[].wa_id` as the customer's phone, falling back to `from`. Do not assume the id is always a phone number (Meta is introducing business-scoped user ids); treat it as an opaque string and use it as the thread id.
- Send: `POST https://graph.facebook.com/{GRAPH_API_VERSION}/{META_PHONE_NUMBER_ID}/messages`, header `Authorization: Bearer META_ACCESS_TOKEN`, JSON. Text: `{"messaging_product":"whatsapp","recipient_type":"individual","to":..,"type":"text","text":{"body":..}}`. Document: `"type":"document","document":{"link":..,"filename":..,"caption":..}`. Template: `"type":"template","template":{"name":..,"language":{"code":..},"components":[{"type":"body","parameters":[{"type":"text","text":..}]}]}`. Keep retries and DRY_RUN logging (including `document` entries) exactly as now.
- Config: remove Gupshup variables; add `META_ACCESS_TOKEN`, `META_PHONE_NUMBER_ID`, `META_VERIFY_TOKEN`, `META_APP_SECRET`, `GRAPH_API_VERSION=v23.0`; the owner alert template variable stays (name only).
- Update `scripts/simulate.py` to post Meta-format payloads, README (Meta setup, tunnel, webhook), and tests (respx for the Graph API).
**Done when:** verification handshake passes and fails correctly; a valid-signature text payload gets a reply in DRY_RUN; an invalid signature gets 403 and no processing; a duplicate message id is processed once; a `statuses` payload is ignored; document, text and template sends produce the correct JSON (tested with respx); all earlier tests still pass.

### M6: Excel inventory (the client's spreadsheet becomes the source of truth)
`ExcelSource` (openpyxl) reads `INVENTORY_EXCEL_PATH`, sheets `Projects` and `Units`, header row, same column names as the JSON files (status values `Available|Booked|Hold|Unknown`, case-insensitive), selected with `INVENTORY_SOURCE=excel`.
- Reload when the file's modified time changes (checked at most every 30 seconds). Skip bad rows (missing `wing` or `flat_no`, non-numeric money, duplicate key, `total` not equal to the sum of parts) and report them. If the whole file fails to load, keep serving the last good data and log an ERROR.
- `GET /admin/inventory/status` (rows loaded, rows skipped with reasons, loaded-at time) and `POST /admin/inventory/upload` (admin token; multipart `.xlsx`; validate, write atomically, reload; reject if invalid).
- `scripts/export_inventory_xlsx.py` writes `inventory.xlsx` from the current JSON files, to use as the client's template.
- Prompt: only mention counts such as "2 flats left" when every flat of that type has a known status.
**Done when:** tests with generated xlsx fixtures cover a valid load, a skipped bad row, a reload after the file changes, a corrupt file keeping the last good data, and an upload accepted and rejected.

### M7: Voice (future; do not build until asked)
- Voice notes: `transcribe_audio(url)` downloads the Gupshup audio and runs speech-to-text with Indian-language support → `handle_message`; optional voice-note reply via text-to-speech.
- Calls: an outbound/inbound voice agent reusing the `leads` table and the same graph.

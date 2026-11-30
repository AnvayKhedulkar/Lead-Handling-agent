# SPEC: Real Estate WhatsApp Lead Agent

A WhatsApp sales assistant for a real-estate builder or broker. It answers questions about the client's projects, qualifies leads (budget, location, BHK, timeline), alerts the sales team about promising leads, and steps aside when a human takes over.

Customers message the business's WhatsApp number (via Gupshup). Gupshup calls our webhook, our agent replies through Gupshup's API.

---

## 1. Stack

- Python 3.12 (system install, via `uv`), FastAPI + uvicorn (**single worker**), httpx (async)
- langgraph, langchain-openai (OpenRouter-compatible base URL), langgraph-checkpoint-sqlite (`AsyncSqliteSaver`), aiosqlite
- pydantic-settings, aiosmtplib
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
    outbound.py        send_text(), send_template() (DRY_RUN aware)
    formatting.py      to_whatsapp(text)
  pipeline/
    debounce.py        Per-phone buffer, timer, lock
    handler.py         handle_message(phone, name, text): channel-agnostic entry point
    media.py           Non-text handling; transcribe_audio() stub (M5)
  agent/
    state.py           LeadState
    prompts.py         System prompt
    tools.py           search_listings, update_lead, handoff_to_sales
    graph.py           build_graph(checkpointer)
  store/db.py          aiosqlite schema + queries
  alerts/notify.py     notify_sales(lead)
data/listings.json     Property data (sample, fictional)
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
- Other types (`audio`, `image`, `video`, `file`, `location`, `contact`, ...) → `media.py`: reply politely that only text is supported for now (respecting opt-out/handoff). `audio` calls `transcribe_audio(url)`, which returns `None` until M5.
- Ignore `message-event`, `user-event`, `billing-event`, `system-event`.

### 4.2 Outbound
- `send_text(phone, text)`: `POST GUPSHUP_API_URL` (default `https://api.gupshup.io/wa/api/v1/msg`), form-urlencoded: `channel=whatsapp`, `source`, `destination`, `src.name`, `message=json.dumps({"type":"text","text":...})`; header `apikey`.
- `send_template(phone, template_id, params)`: `POST GUPSHUP_TEMPLATE_API_URL` (default `https://api.gupshup.io/wa/api/v1/template/msg`), `template=json.dumps({"id":..., "params":[...]})`.
- Retry twice on timeout/5xx with backoff. Split text over 4000 chars.
- `DRY_RUN=true`: don't call Gupshup; log and append `{"to","text"|"template","at"}` to `data/dry_run_outbox.jsonl`.

### 4.3 Formatting (`to_whatsapp`)
`**x**`→`*x*`; `# Heading`→`*Heading*`; tables → `- ` bullet lines; strip code fences; collapse 3+ newlines to 2; trim.

### 4.4 Database (`data/app.sqlite`)
- `leads(phone PK, name, intent, budget, preferred_location, property_type, listing_id, timeline, purpose, summary, last_alerted_intent, created_at, updated_at)`
- `handoff(phone PK, active INT, until TEXT, reason, updated_at)`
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
- `LeadState` = `MessagesState` + `phone`, `customer_name`, `intent` (`Unknown|Low|Probable|Interested`, default `Unknown`), `budget`, `preferred_location`, `property_type`, `listing_id`, `timeline`, `purpose`, `handed_off` (bool).
- Graph: `agent` node (LLM with bound tools) ⇄ `ToolNode`; route to END when there are no tool calls; END right after a successful `handoff_to_sales`.
- Model: `ChatOpenAI(base_url=LLM_BASE_URL, api_key=OPENROUTER_API_KEY, model=LLM_MODEL, temperature=0.3)`.
- Tools update state by returning `Command(update=...)` (with `InjectedToolCallId`), and also upsert the `leads` table.

Tools:
- `search_listings(location?, bhk?, max_budget_lakh?, query?)`: filters `data/listings.json`, returns the top 3 as compact text. The only source of project facts.
- `update_lead(intent?, budget?, preferred_location?, property_type?, listing_id?, timeline?, purpose?, name?)`: saves what the customer revealed.
- `handoff_to_sales(summary, reason, needs_human: bool)`: upserts the lead summary, calls `notify_sales` (once per lead per intent level, using `last_alerted_intent`), and if `needs_human`, sets handoff active until now + `HANDOFF_HOURS`. Returns text telling the customer a sales executive will contact them on this number shortly.

Intent rules (put in the prompt):
- **Low**: browsing, no budget/timeline, timeline over 6 months, or price curiosity only.
- **Probable**: at least 2 of budget/location/BHK/timeline shared and timeline ≤ 6 months, or detailed questions about one listing.
- **Interested**: asks for a site visit, callback, final price or booking, or timeline ≤ 3 months with budget matching a listing.

Actions: **Probable** → `handoff_to_sales(needs_human=false)` (alert only; bot continues). **Interested**, a callback/site-visit request, or a request for a human → `handoff_to_sales(needs_human=true)`.

System prompt rules:
- Assistant for `{BUSINESS_NAME}`; only discuss its projects and buying with it (no general chit-chat, per WhatsApp policy).
- Never invent projects, prices, availability or RERA details; use `search_listings`. If unsure, offer a callback.
- Ask one question at a time; collect requirements naturally; call `update_lead` whenever something new is learned.
- Reply in the customer's language and script (English, Hindi, Marathi, Hinglish).
- Short replies (usually under 60 words); WhatsApp formatting (`*bold*`, `- ` bullets, no tables or headers).
- No legal, loan or discount promises; refer those to the sales team.

### 4.7 Alerts (`notify_sales`)
- `ALERT_CHANNELS` (comma list): `email`, `whatsapp`. Default `email`.
- Email: SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO`). Subject: `New {intent} lead: {name} ({phone})`.
- WhatsApp: `send_template` to each of `SALES_TEAM_NUMBERS`, template `SALES_ALERT_TEMPLATE_ID`, params `[name, phone, intent, summary≤500 chars]`.
- One channel failing must not block the others; log failures. Respect `DRY_RUN` (email is logged to the outbox too).

### 4.8 Admin (header `X-Admin-Token: ADMIN_TOKEN`)
- `GET /health` (no auth)
- `GET /admin/leads`, `GET /admin/leads/{phone}`
- `POST /admin/handoff/{phone}/start`, `POST /admin/handoff/{phone}/release`

### 4.9 Listings (`data/listings.json`)
A list of: `id`, `project_name`, `builder`, `locality`, `city`, `status` (`ready|under_construction`), `possession`, `rera_id`, `units` `[{bhk, carpet_sqft, price_min_lakh, price_max_lakh}]`, `amenities[]`, `highlights`, `brochure_url`. Create 5 clearly fictional samples in "Sample City".

### 4.10 Simulator (`scripts/simulate.py`)
- `--phone`, `--name`, then messages as args (sent 0.5 s apart) or `--chat` for an interactive loop.
- Posts v2 payloads to `http://localhost:8000/webhook/gupshup?token=...` (token read from `.env`).
- In DRY_RUN, prints replies for that phone by watching `data/dry_run_outbox.jsonl`.

## 5. Config (`.env`, plus `.env.example` with empty secrets)

`OPENROUTER_API_KEY`, `LLM_BASE_URL=https://openrouter.ai/api/v1`, `LLM_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free`, `BUSINESS_NAME`, `GUPSHUP_API_KEY`, `GUPSHUP_APP_NAME`, `GUPSHUP_SOURCE_NUMBER`, `GUPSHUP_API_URL`, `GUPSHUP_TEMPLATE_API_URL`, `WEBHOOK_TOKEN`, `ADMIN_TOKEN`, `DRY_RUN=true`, `DEBOUNCE_SECONDS=3`, `MAX_DEBOUNCE_SECONDS=10`, `HANDOFF_HOURS=48`, `MAX_REPLIES_PER_HOUR=30`, `ALERT_CHANNELS=email`, `SALES_TEAM_NUMBERS`, `SALES_ALERT_TEMPLATE_ID`, `SMTP_HOST`, `SMTP_PORT=587`, `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_TO`, `DATA_DIR=data`, `LOG_LEVEL=INFO`.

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
`LeadState`, prompt, `search_listings`, `update_lead`, graph with `AsyncSqliteSaver` (thread_id = phone), sample listings; wire into step 6. `handoff_to_sales` can be a stub that only logs.
**Done when:** fake-model tests cover the tool calls and state updates; with a real key, the simulator conversation asks qualifying questions, quotes only listings data, and remembers context after a server restart.

### M4: Handoff and alerts
Full `handoff_to_sales` and intent actions (4.6), `notify_sales` (4.7). README: Gupshup setup (callback URL with token), suggested sales-alert template text to submit for approval ("New lead: {{1}} ({{2}}). Intent: {{3}}. Summary: {{4}}"), a cloudflared tunnel for local testing, and deployment notes (single worker, persistent disk for `data/`).
**Done when:** Interested → alert + handoff + bot silent; Probable → alert only, once; alert channel failure is isolated; DRY_RUN covers everything.

### M5: Voice (future; do not build until asked)
- Voice notes: `transcribe_audio(url)` downloads the Gupshup audio and runs speech-to-text with Indian-language support → `handle_message`; optional voice-note reply via text-to-speech.
- Calls: an outbound/inbound voice agent reusing the `leads` table and the same graph.

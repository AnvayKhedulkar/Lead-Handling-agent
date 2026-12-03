"""Exercise owner handoffs through the webhook with a scripted model.
Use temporary SQLite files, dry-run outbox entries and mocked providers.
"""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import AsyncMock

import aiosqlite
import httpx
from langchain_core.messages import AIMessage, ToolMessage
import pytest

from app.agent import alerts
from app.config import Settings
from app.whatsapp.outbound import WhatsAppClient
from app.main import create_app
from app.store.db import OWNER_HANDOFF_COLUMNS, get_lead, initialize
from test_agent import ScriptedModel, call_tool
from test_pipeline import ADMIN, PHONE, post

pytestmark = pytest.mark.asyncio


@pytest.fixture
def settings(tmp_path, fictional_inventory_dir):
    return Settings(
        _env_file=None, data_dir=tmp_path, inventory_dir=fictional_inventory_dir,
        dry_run=True, owner_name="Mira",
        admin_token="test-admin", debounce_seconds=0.01, meta_phone_number_id="12345",
        alert_channels="email, whatsapp", owner_numbers="15550100199",
        owner_alert_template_id="owner-template", alert_email_to="owner@example.test",
    )


async def outbox(app, settings):
    async with asyncio.timeout(2):
        while app.state.debouncer.queues:
            await asyncio.sleep(0.01)
    return [json.loads(line) for line in settings.outbox_path.read_text(encoding="utf-8").splitlines()]


async def test_visit_requires_readback_and_yes_then_pauses(settings, monkeypatch, respx_mock):
    smtp = AsyncMock(side_effect=AssertionError("SMTP called in dry run"))
    monkeypatch.setattr(alerts.aiosmtplib, "send", smtp)
    project = "Fictional Fern Court"
    readback = f"Can I request {project} on Saturday from 2 to 4 pm?"
    summary = "2 BHK buyer. " + "x" * 520
    model = ScriptedModel(messages=iter([
        call_tool("update_lead", {"intent": "Interested", "property_type": "2 BHK"}),
        AIMessage(content=f"Would you like to visit {project}?"),
        call_tool("update_lead", {"visit_listing_id": "sample-01", "visit_date": "Saturday"}),
        AIMessage(content="What time window works for you?"),
        call_tool("update_lead", {"visit_time": "2 to 4 pm", "wing": "A", "flat_no": "102"}),
        AIMessage(content=readback),
        AIMessage(content="Please say yes if you'd like me to request those details."),
        call_tool("handoff_to_owner", {"reason": "site_visit", "summary": summary}),
        call_tool("handoff_to_owner", {"reason": "site_visit", "summary": summary}),
        call_tool("handoff_to_owner", {"reason": "site_visit", "summary": summary}),
    ]))
    app = create_app(settings, model=model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        for count, text in enumerate(("What's the final price for a 2 BHK?",
                                      "Yes, on Saturday", "2 to 4 pm", "Maybe"), start=1):
            await post(http, str(count), text)
            entries = await outbox(app, settings)
            assert len(entries) == count
            assert all("text" in entry for entry in entries)
        assert entries[-2]["text"] == readback
        assert (await get_lead(app.state.db, PHONE))["alerted_at"] is None
        assert "wait for their explicit yes" in model.history[0][0].text

        await post(http, "confirmed", "Yes, those details are right")
        entries = await outbox(app, settings)
        assert entries[-1]["text"] == (
            "I've requested the site visit. Mira will contact you on this number to confirm."
        )
        email, whatsapp = entries[-3:-1]
        assert email["to"] == "owner@example.test"
        assert email["email"]["subject"] == f"Site visit request: Lead ({PHONE})"
        assert f"summary: {summary}" in email["email"]["body"]
        assert "wing: A" in email["email"]["body"] and "flat_no: 102" in email["email"]["body"]
        assert whatsapp["to"] == "15550100199"
        assert whatsapp["template"] == {"id": "owner-template", "params": [
            "Site visit request", "Lead", PHONE, f"{project} / wing A, flat 102",
            "Saturday / 2 to 4 pm", summary[:500],
        ]}
        lead = (await http.get(f"/admin/leads/{PHONE}", headers=ADMIN)).json()
        assert lead["visit_listing_id"] == "sample-01"
        assert (lead["wing"], lead["flat_no"]) == ("A", "102")
        assert lead["visit_date"] == "Saturday" and lead["visit_time"] == "2 to 4 pm"
        assert lead["handoff_reason"] == "site_visit" and lead["alerted_at"]
        assert lead["alert_status"] == "sent"

        await post(http, "muted", "What about parking?")
        assert await outbox(app, settings) == entries
        assert len(model.history) == 8

        await http.post(f"/admin/handoff/{PHONE}/release", headers=ADMIN)
        await post(http, "resubmitted", "Yes, please still request those visit details")
        assert len(await outbox(app, settings)) == len(entries) + 1
        assert (await get_lead(app.state.db, PHONE))["alerted_at"] == lead["alerted_at"]

        expired = (datetime.now(UTC) - timedelta(hours=settings.handoff_hours + 1)).isoformat()
        await app.state.db.execute("UPDATE handoff SET until = ? WHERE phone = ?", (expired, PHONE))
        await app.state.db.execute("UPDATE leads SET alerted_at = ? WHERE phone = ?", (expired, PHONE))
        await post(http, "new-window", "Yes, please request those visit details again")
        assert len(await outbox(app, settings)) == len(entries) + 4
    smtp.assert_not_awaited()
    assert not respx_mock.calls


@pytest.mark.parametrize(
    ("reason", "details", "reply", "error"),
    [
        ("site_visit", {"budget": "70 lakh"}, "Which project would you like to visit?", "missing project"),
        ("site_visit", {"budget": "70 lakh", "visit_listing_id": "bogus", "visit_date": "Monday",
                        "visit_time": "afternoon"}, "Which listed project?", "that listing ID"),
        ("callback", {"name": "Sam"}, "What type of home are you looking for?", "budget or property type"),
    ],
)
async def test_invalid_handoff_returns_to_model(settings, reason, details, reply, error):
    model = ScriptedModel(messages=iter([
        call_tool("update_lead", details),
        call_tool("handoff_to_owner", {"reason": reason, "summary": "Follow-up"}),
        AIMessage(content=reply),
    ]))
    app = create_app(settings, model=model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        await post(http, "incomplete", "Can you arrange that?")
        entries = await outbox(app, settings)
        assert len(entries) == 1 and entries[0]["text"].endswith(reply)
        tool_error = model.history[-1][-1]
        assert isinstance(tool_error, ToolMessage) and error in tool_error.text
        assert not await app.state.db.execute_fetchall("SELECT 1 FROM handoff")
        assert (await get_lead(app.state.db, PHONE))["alerted_at"] is None


async def test_probable_is_saved_and_declined_visit_can_become_callback(settings):
    model = ScriptedModel(messages=iter([
        call_tool("update_lead", {"intent": "Probable", "budget": "70 lakh", "timeline": "5 months"}),
        AIMessage(content="Which locality works for you?"),
        AIMessage(content="Would you like a site visit first?"),
        call_tool("handoff_to_owner", {"reason": "callback", "summary": "Customer prefers a call",
                                       "reply_language": "hinglish"}),
    ]))
    app = create_app(settings, model=model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        await post(http, "probable", "Budget 70 lakh, looking to buy in five months")
        assert len(await outbox(app, settings)) == 1
        lead, = (await http.get("/admin/leads", headers=ADMIN)).json()
        assert lead["intent"] == "Probable" and lead["alerted_at"] is None
        assert lead["alert_status"] is None
        await post(http, "call", "Can Mira call me?")
        entries = await outbox(app, settings)
        assert len(entries) == 2 and entries[-1]["text"] == "Would you like a site visit first?"
        await post(http, "declined", "Nahi, abhi phone par baat karni hai")
        email, whatsapp, acknowledgment = (await outbox(app, settings))[2:]
        assert email["email"]["subject"] == f"Callback request: Lead ({PHONE})"
        assert whatsapp["template"]["params"][3:5] == ["-", "-"]
        assert acknowledgment["text"].startswith("Callback ki request note kar li hai. ")
        assert (await get_lead(app.state.db, PHONE))["handoff_reason"] == "callback"


@pytest.mark.parametrize("failed_channels", [{"email"}, {"whatsapp"}, {"email", "whatsapp"}])
async def test_alert_channel_failures_are_isolated(settings, monkeypatch, respx_mock, caplog,
                                                  failed_channels):
    settings = settings.model_copy(update={
        "dry_run": False, "smtp_host": "smtp.example.test", "smtp_user": "bot@example.test",
    })
    smtp = AsyncMock(side_effect=TimeoutError() if "email" in failed_channels else None)
    monkeypatch.setattr(alerts.aiosmtplib, "send", smtp)
    route = respx_mock.post("https://graph.facebook.com/v23.0/12345/messages").respond(
        400 if "whatsapp" in failed_channels else 200
    )
    lead = {"phone": PHONE, "name": "Sam", "summary": "Callback please", "budget": "70 lakh"}
    async with httpx.AsyncClient() as http:
        sent = await alerts.notify_owner(WhatsAppClient(settings, http), lead, "callback", None)
        assert sent == (len(failed_channels) == 1)
    smtp.assert_awaited_once()
    assert smtp.call_args.args[0]["Subject"] == f"Callback request: Sam ({PHONE})"
    assert route.call_count == 1
    for channel in failed_channels:
        assert f"owner {channel} alert failed" in caplog.text.lower()
    assert not settings.outbox_path.exists()


async def test_exhausted_retries_log_error_and_do_not_deduplicate(settings, monkeypatch, caplog):
    delivery = AsyncMock(side_effect=[False, False, False, False, True])
    monkeypatch.setattr(alerts, "notify_owner", delivery)
    delays = []
    finish = alerts.store.finish_owner_alert

    async def skip_delay(db, phone, attempts, sent, retry_after):
        delays.append(retry_after)
        await finish(db, phone, attempts, sent, 0 if retry_after is not None else None)

    monkeypatch.setattr(alerts.store, "finish_owner_alert", skip_delay)
    handoff = call_tool("handoff_to_owner", {"reason": "callback", "summary": "Please call"})
    model = ScriptedModel(messages=iter([
        call_tool("update_lead", {"budget": "70 lakh"}), handoff,
        call_tool("handoff_to_owner", {"reason": "callback", "summary": "Please call again"}),
    ]))
    app = create_app(settings, model=model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        await post(http, "first", "I'd still prefer a call")
        async with asyncio.timeout(2):
            while True:
                leads = (await http.get("/admin/leads", headers=ADMIN)).json()
                if leads and leads[0]["alert_status"] == "failed":
                    break
                await asyncio.sleep(0.01)
        assert len(await outbox(app, settings)) == 1
        assert leads[0]["alerted_at"] is None
        assert delays == [60, 300, 900, None]
        assert delivery.await_count == 4
        assert any(record.levelname == "ERROR" and "after 4 attempts" in record.message
                   for record in caplog.records)

        await http.post(f"/admin/handoff/{PHONE}/release", headers=ADMIN)
        await post(http, "resubmitted", "Please try calling me again")
        assert len(await outbox(app, settings)) == 2
        lead = (await http.get(f"/admin/leads/{PHONE}", headers=ADMIN)).json()
        assert lead["alert_status"] == "sent" and lead["alerted_at"]
        assert delivery.await_count == 5


async def test_pending_retry_resumes_after_restart_and_deduplicates(settings, monkeypatch):
    delivery = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(alerts, "notify_owner", delivery)
    model = ScriptedModel(messages=iter([
        call_tool("update_lead", {"budget": "70 lakh"}),
        call_tool("handoff_to_owner", {"reason": "callback", "summary": "Please call"}),
        call_tool("handoff_to_owner", {"reason": "callback", "summary": "Still waiting"}),
    ]))
    app = create_app(settings, model=model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        await post(http, "first", "I'd still prefer a call")
        assert len(await outbox(app, settings)) == 1
        lead, = (await http.get("/admin/leads", headers=ADMIN)).json()
        assert lead["alert_status"] == "pending" and lead["alerted_at"] is None
        await http.post(f"/admin/handoff/{PHONE}/release", headers=ADMIN)
        await post(http, "resubmitted", "Please still call me")
        assert len(await outbox(app, settings)) == 2
        assert delivery.await_count == 1

    async with aiosqlite.connect(settings.data_dir / "app.sqlite", isolation_level=None) as db:
        due = datetime.now(UTC).isoformat()
        await db.execute("UPDATE leads SET alert_retry_at = ? WHERE phone = ?", (due, PHONE))

    restarted = create_app(settings)
    async with restarted.router.lifespan_context(restarted):
        async with asyncio.timeout(2):
            while True:
                lead = await get_lead(restarted.state.db, PHONE)
                if lead["alert_status"] == "sent":
                    break
                await asyncio.sleep(0.01)
        assert lead["alerted_at"] >= due
        assert delivery.await_count == 2


async def test_initialize_migrates_existing_leads(tmp_path):
    async with aiosqlite.connect(tmp_path / "app.sqlite", isolation_level=None) as db:
        await db.execute(
            "CREATE TABLE leads (phone TEXT PRIMARY KEY, name TEXT, intent TEXT, budget TEXT, "
            "preferred_location TEXT, property_type TEXT, listing_id TEXT, timeline TEXT, purpose TEXT, "
            "summary TEXT, last_alerted_intent TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        await db.execute(
            "INSERT INTO leads (phone, name, summary, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (PHONE, "Sam", "Previous notes", "old", "old"),
        )
        await initialize(db)
        await initialize(db)
        lead = await get_lead(db, PHONE)
        assert [lead[field] for field in OWNER_HANDOFF_COLUMNS] == [None] * 5
        assert lead["wing"] is None and lead["flat_no"] is None
        assert lead["alert_status"] is None
        assert (lead["name"], lead["summary"], lead["created_at"]) == ("Sam", "Previous notes", "old")

        # Earlier versions saved delivery attempts in alerted_at. They must not suppress retries.
        stamp = datetime.now(UTC).isoformat()
        await db.execute("UPDATE leads SET alerted_at = ? WHERE phone = ?", (stamp, PHONE))
        assert await alerts.store.record_owner_handoff(tmp_path, PHONE, 48, "callback",
                                                      {"summary": "Call requested"})
        lead = await get_lead(db, PHONE)
        assert lead["alert_status"] == "pending" and lead["alerted_at"] is None

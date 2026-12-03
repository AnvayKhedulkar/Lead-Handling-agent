"""Verify M2 batching, reply gates, and admin controls in-process.
Use temporary databases and the dry-run outbox for integration assertions.
"""

import asyncio
from datetime import UTC, datetime, timedelta
import json

import aiosqlite
import httpx
import pytest
import pytest_asyncio
from openai import RateLimitError

from app.config import Settings
from app.whatsapp.inbound import parse_inbound
from app.whatsapp.outbound import WhatsAppClient
from app.main import create_app
from app.pipeline.debounce import Debouncer
from app.pipeline.handler import COMMAND_REPLIES, ERROR_REPLY, PRIVACY_NOTICE
from conftest import EchoModel

PHONE = "15550100100"
ADMIN = {"X-Admin-Token": "test-admin"}
pytestmark = pytest.mark.asyncio


def inbound(message_id, text, kind="text", *, phone=PHONE, timestamp=None):
    message = {"id": message_id, "type": kind, "from": phone}
    if kind == "text":
        message["text"] = {"body": text}
    if timestamp is not None:
        message["timestamp"] = str(int(timestamp.timestamp()))
    return {"entry": [{"changes": [{"value": {
        "messages": [message],
        "contacts": [{"wa_id": phone, "profile": {"name": "Lead"}}],
    }}]}]}


@pytest_asyncio.fixture
async def pipeline(tmp_path, fictional_inventory_dir):
    settings = Settings(
        _env_file=None, admin_token="test-admin",
        dry_run=True, data_dir=tmp_path, inventory_dir=fictional_inventory_dir,
        debounce_seconds=0.15, max_debounce_seconds=0.3,
        max_replies_per_hour=2,
    )
    app = create_app(settings, model=EchoModel())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        yield app, http, settings


async def post(http, message_id, text, kind="text"):
    response = await http.post("/webhook", json=inbound(message_id, text, kind))
    assert response.status_code == 200


async def pending_replies(app, settings):
    async with asyncio.timeout(2):
        while app.state.debouncer.queues:
            await asyncio.sleep(0.01)
    if not settings.outbox_path.exists():
        return []
    return [
        json.loads(line)["text"]
        for line in settings.outbox_path.read_text(encoding="utf-8").splitlines()
    ]


async def test_batch_rate_limit_and_first_contact(pipeline):
    app, http, settings = pipeline
    for number, text in enumerate(("Hello", "Buy", "Apartment")):
        await post(http, str(number), text)
    assert not settings.outbox_path.exists()
    assert await pending_replies(app, settings) == [f"{PRIVACY_NOTICE}\nHello\nBuy\nApartment"]
    await post(http, "second", "Please do not STOP here")
    assert (await pending_replies(app, settings))[-1] == "Please do not STOP here"
    await post(http, "limited", "Did you get that?")
    assert len(await pending_replies(app, settings)) == 2
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    await app.state.db.execute("UPDATE reply_log SET at = ?", (old,))
    await post(http, "after-window", "Hello again")
    assert (await pending_replies(app, settings))[-1] == "Hello again"


async def test_admin_handoff_expiry_and_media(pipeline):
    app, http, settings = pipeline
    handoff = f"/admin/handoff/{PHONE}"
    assert (await http.get("/admin/leads")).status_code == 403
    assert (await http.get("/admin/leads", headers=ADMIN)).json() == []
    assert (await http.get(f"/admin/leads/{PHONE}", headers=ADMIN)).status_code == 404
    response = await http.post(f"{handoff}/start", headers=ADMIN, json={"reason": "Sales call"})
    assert response.json()["active"] is True
    await post(http, "muted-media", "", "image")
    assert await pending_replies(app, settings) == []
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    await app.state.db.execute("UPDATE handoff SET until = ? WHERE phone = ?", (past, PHONE))
    await post(http, "expired", "Hello")
    assert await pending_replies(app, settings) == [f"{PRIVACY_NOTICE}\nHello"]
    assert (await app.state.db.execute_fetchall("SELECT active FROM handoff"))[0][0] == 0
    assert (await http.get(f"/admin/leads/{PHONE}", headers=ADMIN)).json()["name"] == "Lead"
    assert len((await http.get("/admin/leads", headers=ADMIN)).json()) == 1
    await http.post(f"{handoff}/start", headers=ADMIN)
    assert (await http.post(f"{handoff}/release", headers=ADMIN)).json() == {"active": False}
    await post(http, "released", "Back")
    assert (await pending_replies(app, settings))[-1] == "Back"


async def test_commands_delete_only_matching_checkpoint_thread(pipeline):
    app, http, settings = pipeline
    await post(http, "contact", "Hello")
    await pending_replies(app, settings)
    await post(http, "stop", "  sToP ")
    await post(http, "opted-out", "", "audio")
    assert (await pending_replies(app, settings))[-1] == COMMAND_REPLIES["STOP"]
    assert len(await pending_replies(app, settings)) == 2
    await post(http, "start", "start")
    assert (await pending_replies(app, settings))[-1] == COMMAND_REPLIES["START"]
    other = inbound("other-contact", "Hello", phone="15550100101")
    await http.post("/webhook", json=other)
    await pending_replies(app, settings)
    await http.post(f"/admin/handoff/{PHONE}/start", headers=ADMIN)
    async with aiosqlite.connect(settings.data_dir / "checkpoints.sqlite") as checkpoint_db:
        await post(http, "delete", "delete my data")
        assert (await pending_replies(app, settings))[-1] == COMMAND_REPLIES["DELETE MY DATA"]
        for table in ("checkpoints", "writes"):
            assert await checkpoint_db.execute_fetchall(
                f"SELECT DISTINCT thread_id FROM {table}"
            ) == [("15550100101",)]
    assert (await http.get(f"/admin/leads/{PHONE}", headers=ADMIN)).status_code == 404
    assert not await app.state.db.execute_fetchall("SELECT 1 FROM handoff")
    await post(http, "new-contact", "Back again")
    assert (await pending_replies(app, settings))[-1] == f"{PRIVACY_NOTICE}\nBack again"


async def test_delivery_failure_sends_one_fallback(pipeline, monkeypatch):
    app, http, settings = pipeline
    send_text = WhatsAppClient.send_text
    attempts = 0

    async def fail_once(self, phone, text):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("test failure")
        await send_text(self, phone, text)

    monkeypatch.setattr(WhatsAppClient, "send_text", fail_once)
    await post(http, "failure", "Hello")
    assert await pending_replies(app, settings) == [f"{PRIVACY_NOTICE}\n{ERROR_REPLY}"]
    assert attempts == 2


@pytest.mark.parametrize("rate_limited", [False, True])
async def test_model_failure_sends_one_apology_and_can_recover(pipeline, monkeypatch, rate_limited):
    app, http, settings = pipeline
    call = EchoModel._call
    attempts = 0

    def fail_once(self, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if rate_limited:
                response = httpx.Response(429, request=httpx.Request("POST", "https://model.test"))
                raise RateLimitError("Test rate limit", response=response, body=None)
            raise RuntimeError("Test model failure")
        return call(self, *args, **kwargs)

    monkeypatch.setattr(EchoModel, "_call", fail_once)
    await post(http, "failed-turn", "Hello")
    assert await pending_replies(app, settings) == [f"{PRIVACY_NOTICE}\n{ERROR_REPLY}"]
    assert attempts == 1
    await post(http, "next-turn", "Try again")
    assert (await pending_replies(app, settings))[-1] == "Try again"
    assert attempts == 2


async def test_max_delay_and_arrivals_during_run():
    entered = asyncio.Event()
    release = asyncio.Event()
    batches = []

    async def handle(phone, messages):
        batches.append([message.id for message in messages])
        if len(batches) == 1:
            entered.set()
            await release.wait()

    debouncer = Debouncer(handle, quiet_seconds=60, max_seconds=0.05)
    debouncer.enqueue(parse_inbound(inbound("first", "Hello"))[0])
    async with asyncio.timeout(1):
        await entered.wait()
    debouncer.enqueue(parse_inbound(inbound("next", "Buy"))[0])
    debouncer.enqueue(parse_inbound(inbound("last", "Apartment"))[0])
    await asyncio.sleep(0.06)
    assert batches == [["first"]]
    release.set()
    await debouncer.close()
    assert batches == [["first"], ["next", "last"]]

"""Exercise the webhook through FastAPI with temporary local storage.
Use an in-process client and verify that dry-run delivery makes no HTTP calls.
"""

import asyncio
import hmac
import json
import logging

import aiosqlite
import httpx
import pytest
import pytest_asyncio
import respx

from app.config import Settings
from app.whatsapp.inbound import parse_inbound
from app.main import create_app
from app.pipeline.handler import PRIVACY_NOTICE
from conftest import EchoModel


WEBHOOK = "/webhook"
TOKEN = "test-webhook-token"
SECRET = "test-app-secret"
VERIFY = {"hub.mode": "subscribe", "hub.verify_token": TOKEN, "hub.challenge": "00742"}
pytestmark = pytest.mark.asyncio


@pytest.fixture
def settings(tmp_path, fictional_inventory_dir):
    return Settings(
        _env_file=None, meta_verify_token=TOKEN, meta_app_secret=SECRET, dry_run=True, data_dir=tmp_path,
        inventory_dir=fictional_inventory_dir,
        debounce_seconds=0.03, max_debounce_seconds=0.1,
    )


@pytest_asyncio.fixture
async def client(settings):
    app = create_app(settings, model=EchoModel())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        yield http


def callback(kind="text", content=None):
    message = {"id": "message-1", "type": kind, "from": "15550100100", "timestamp": "1700000000"}
    message[kind] = {"body": "Hello **there**"} if content is None else content
    return {"entry": [{"changes": [{"value": {
        "messages": [message],
        "contacts": [{"wa_id": "15550100100", "profile": {"name": "Test Lead"}}],
    }}]}]}


def signed(body, secret=SECRET):
    return {
        "content-type": "application/json",
        "X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, "sha256").hexdigest(),
    }


async def post_signed(client, payload):
    body = json.dumps(payload, indent=2, ensure_ascii=False).encode()
    return await client.post(WEBHOOK, content=body, headers=signed(body))


async def test_health(client):
    assert (await client.get("/health")).json() == {"status": "ok"}


@pytest.mark.parametrize("key", ["hub.mode", "hub.verify_token", "hub.challenge"])
async def test_bad_challenge_is_rejected(client, settings, key):
    params = dict(VERIFY)
    del params[key]
    assert (await client.get(WEBHOOK, params=params)).status_code == 403
    assert not settings.outbox_path.exists()


@pytest.mark.parametrize("changes", [{"hub.mode": "unsubscribe"}, {"hub.verify_token": "🚫"}])
async def test_bad_mode_or_token_is_rejected(client, settings, changes):
    assert (await client.get(WEBHOOK, params=VERIFY | changes)).status_code == 403
    assert not settings.outbox_path.exists()


async def test_get_validates_webhook(client, settings):
    response = await client.get(WEBHOOK, params=VERIFY)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == VERIFY["hub.challenge"]
    assert not settings.outbox_path.exists()


@pytest.mark.parametrize("signature", [None, "invalid", "tampered"])
async def test_invalid_signature_is_rejected_without_claiming(client, settings, signature):
    body = json.dumps(callback()).encode()
    headers = {}
    if signature == "tampered":
        headers = signed(body + b" ")
    elif signature:
        headers["X-Hub-Signature-256"] = signature
    assert (await client.post(WEBHOOK, content=body, headers=headers)).status_code == 403
    async with aiosqlite.connect(settings.data_dir / "app.sqlite") as db:
        assert not await db.execute_fetchall("SELECT 1 FROM processed_messages")
    assert not settings.outbox_path.exists()


async def test_live_post_with_no_secret_is_rejected(settings):
    config = Settings(
        _env_file=None, dry_run=False, data_dir=settings.data_dir, inventory_dir=settings.inventory_dir,
    )
    app = create_app(config, model=EchoModel())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        assert (await http.post(WEBHOOK, json=callback())).status_code == 403
    assert not config.outbox_path.exists()


@pytest.mark.parametrize("body", [b"", b"broken json", b'{"entry":null}', b"\xff"])
async def test_unparseable_body_is_logged_and_acknowledged(client, settings, caplog, body):
    response = await client.post(WEBHOOK, content=body, headers=signed(body))
    assert response.status_code == 200
    assert "Ignoring unparseable Meta webhook body" in caplog.text
    assert not settings.outbox_path.exists()


async def test_delivery_statuses_are_ignored(client, settings, caplog):
    payload = {"entry": [{"changes": [{"value": {"statuses": [{"status": "delivered"}]}}]}]}
    with caplog.at_level(logging.DEBUG, logger="app.whatsapp.inbound"):
        response = await post_signed(client, payload)
    assert response.status_code == 200
    assert "Ignoring Meta webhook delivery statuses" in caplog.text
    assert not settings.outbox_path.exists()


@respx.mock
async def test_echo_is_sent_once_across_restarts(settings):
    for _ in range(2):
        app = create_app(settings, model=EchoModel())
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
        ):
            response = await post_signed(http, callback())
            assert response.status_code == 200

    entry, = map(json.loads, settings.outbox_path.read_text(encoding="utf-8").splitlines())
    assert entry["to"] == "15550100100"
    assert entry["text"] == f"{PRIVACY_NOTICE}\nHello *there*"
    assert entry["at"]


async def test_non_text_message_gets_text_only_reply(client, settings):
    response = await post_signed(client, callback("audio", {"id": "media-1"}))
    assert response.status_code == 200
    async with asyncio.timeout(2):
        while not settings.outbox_path.exists() or not settings.outbox_path.stat().st_size:
            await asyncio.sleep(0.01)
    entry = json.loads(settings.outbox_path.read_text(encoding="utf-8"))
    assert entry["text"] == f"{PRIVACY_NOTICE}\nI can only respond to text messages for now."


@pytest.mark.parametrize(
    ("kind", "content", "expected"),
    [("text", {"body": "Hello"}, "Hello"),
     ("interactive", {"type": "button_reply", "button_reply": {"title": "Buy"}}, "Buy"),
     ("interactive", {"type": "list_reply", "list_reply": {"title": "Apartment"}}, "Apartment"),
     ("button", {"text": "Visit"}, "Visit")],
)
async def test_parse_text_and_replies(kind, content, expected):
    message, = parse_inbound(callback(kind, content))
    assert message.id == "message-1"
    assert message.sender.name == "Test Lead"
    assert message.text == expected
    assert message.message_at.timestamp() == 1700000000


async def test_batch_preserves_opaque_customer_ids(client, settings):
    payload = callback()
    payload["entry"][0]["changes"][0]["value"]["contacts"][0]["wa_id"] = "IN.contact-A"
    second_value = {
        "contacts": [{"wa_id": "IN.contact-B", "profile": {"name": "Other Lead"}}],
        "messages": [
            {"id": "message-2", "from": "IN.contact-B", "type": "text", "text": {"body": "Bonjour"}},
            {"id": "message-3", "from": "IN.contact-C", "type": "text", "text": {"body": "नमस्ते"}},
        ],
        "statuses": [{"status": "read"}],
    }
    payload["entry"].append({"changes": [{"value": {"statuses": [{}]}}, {"value": second_value}]})
    assert (await post_signed(client, payload)).status_code == 200
    async with asyncio.timeout(2):
        while True:
            if settings.outbox_path.exists():
                lines = settings.outbox_path.read_text(encoding="utf-8").splitlines(keepends=True)
                if len(lines) == 3 and lines[-1].endswith("\n"):
                    break
            await asyncio.sleep(0.01)
    assert {json.loads(line)["to"] for line in lines} == {
        "IN.contact-A", "IN.contact-B", "IN.contact-C",
    }
    async with aiosqlite.connect(settings.data_dir / "checkpoints.sqlite") as db:
        assert await db.execute_fetchall("SELECT DISTINCT thread_id FROM checkpoints ORDER BY thread_id") == [
            ("IN.contact-A",), ("IN.contact-B",), ("IN.contact-C",),
        ]


async def test_access_logs_omit_webhook_query(client, caplog, monkeypatch):
    access_logger = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access_logger, "propagate", True)
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1", "GET", f"{WEBHOOK}?hub.verify_token={TOKEN}", "1.1", 200,
        )
    assert f"GET {WEBHOOK} HTTP" in caplog.text
    assert TOKEN not in caplog.text

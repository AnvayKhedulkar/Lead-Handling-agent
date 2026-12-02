"""Exercise the webhook through FastAPI with temporary local storage.
Use an in-process client and verify that dry-run delivery makes no HTTP calls.
"""

import asyncio
import json
import logging

import httpx
import pytest
import pytest_asyncio
import respx

from app.config import Settings
from app.gupshup.inbound import parse_inbound
from app.main import create_app
from app.pipeline.handler import PRIVACY_NOTICE
from conftest import EchoModel


WEBHOOK = "/webhook/gupshup"
TOKEN = "test-webhook-token"
pytestmark = pytest.mark.asyncio


@pytest.fixture
def settings(tmp_path, fictional_inventory_dir):
    return Settings(
        _env_file=None, webhook_token=TOKEN, dry_run=True, data_dir=tmp_path,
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
    return {
        "type": "message",
        "payload": {
            "id": "message-1",
            "type": kind,
            "sender": {"phone": "15550100100", "name": "Test Lead"},
            "payload": {"text": "Hello **there**"} if content is None else content,
        },
    }


async def test_health(client):
    assert (await client.get("/health")).json() == {"status": "ok"}


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("params", [{}, {"token": "wrong"}, {"token": "🚫"}])
async def test_bad_token_is_rejected(client, settings, method, params):
    assert (await client.request(method, WEBHOOK, params=params)).status_code == 403
    assert not settings.outbox_path.exists()


async def test_get_validates_webhook(client, settings):
    assert (await client.get(WEBHOOK, params={"token": TOKEN})).status_code == 200
    assert not settings.outbox_path.exists()


@pytest.mark.parametrize("body", [b"", b"broken json", b'{"type":"message"}', b"\xff"])
async def test_unparseable_body_is_logged_and_acknowledged(client, settings, caplog, body):
    response = await client.post(
        WEBHOOK,
        params={"token": TOKEN},
        content=body,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 200
    assert "Ignoring unparseable Gupshup webhook body" in caplog.text
    assert not settings.outbox_path.exists()


@pytest.mark.parametrize("kind", ["message-event", "user-event", "billing-event", "system-event"])
async def test_provider_events_are_ignored(client, settings, kind):
    response = await client.post(WEBHOOK, params={"token": TOKEN}, json={"type": kind})
    assert response.status_code == 200
    assert not settings.outbox_path.exists()


@respx.mock
async def test_echo_is_sent_once_across_restarts(settings):
    for _ in range(2):
        app = create_app(settings, model=EchoModel())
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
        ):
            response = await http.post(WEBHOOK, params={"token": TOKEN}, json=callback())
            assert response.status_code == 200

    entry, = map(json.loads, settings.outbox_path.read_text(encoding="utf-8").splitlines())
    assert entry["to"] == "15550100100"
    assert entry["text"] == f"{PRIVACY_NOTICE}\nHello *there*"
    assert entry["at"]


async def test_non_text_message_gets_text_only_reply(client, settings):
    response = await client.post(
        WEBHOOK, params={"token": TOKEN}, json=callback("audio", {"url": "https://example.test/audio"})
    )
    assert response.status_code == 200
    async with asyncio.timeout(2):
        while not settings.outbox_path.exists() or not settings.outbox_path.stat().st_size:
            await asyncio.sleep(0.01)
    entry = json.loads(settings.outbox_path.read_text(encoding="utf-8"))
    assert entry["text"] == f"{PRIVACY_NOTICE}\nI can only respond to text messages for now."


@pytest.mark.parametrize(
    ("kind", "content", "expected"),
    [("text", {"text": "Hello"}, "Hello"),
     ("button_reply", {"title": "Buy"}, "Buy"),
     ("list_reply", {"title": "Apartment"}, "Apartment")],
)
async def test_parse_text_and_replies(kind, content, expected):
    message = parse_inbound(callback(kind, content))
    assert message.id == "message-1"
    assert message.sender.name == "Test Lead"
    assert message.text == expected


async def test_access_logs_omit_webhook_query(client, caplog, monkeypatch):
    access_logger = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access_logger, "propagate", True)
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1", "GET", f"{WEBHOOK}?token={TOKEN}", "1.1", 200,
        )
    assert f"GET {WEBHOOK} HTTP" in caplog.text
    assert TOKEN not in caplog.text

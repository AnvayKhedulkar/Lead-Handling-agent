"""Exercise brochure tools through the WhatsApp webhook with an offline model.
Verify the dry-run outbox, persistence and isolation of the static file mount.
"""

from datetime import UTC, datetime, timedelta
import json

import httpx
from langchain_core.messages import AIMessage, ToolMessage
import pytest

from app.config import Settings
from app.gupshup.outbound import GupshupClient
from app.main import create_app
from test_agent import ScriptedModel, call_tool
from test_inventory import DATA
from test_owner_handoff import outbox
from test_pipeline import PHONE, inbound

pytestmark = pytest.mark.asyncio
PDF = b"%PDF-1.4\n%%EOF\n"
FILENAME = "Sunrise Apartment brochure.pdf"


def configure(tmp_path, *, filename=None, pdf=None):
    projects = json.loads((DATA / "projects.json").read_text(encoding="utf-8"))
    projects[0]["brochure_file"] = filename
    (tmp_path / "projects.json").write_text(json.dumps(projects), encoding="utf-8")
    (tmp_path / "units.json").write_bytes((DATA / "units.json").read_bytes())
    if pdf is not None:
        (tmp_path / "brochures").mkdir()
        (tmp_path / "brochures" / filename).write_bytes(pdf)
    return Settings(
        _env_file=None, dry_run=True, data_dir=tmp_path,
        webhook_token="test-webhook", public_base_url="https://brochures.example.test",
        debounce_seconds=0.01,
    )


async def request_brochure(settings, message_id, *, timestamp=None):
    model = ScriptedModel(messages=iter([
        call_tool("send_brochure", {"project_id": "sunrise"}),
        AIMessage(content="Would you like to visit Sunrise Apartment?"),
    ]))
    app = create_app(settings, model=model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        body = inbound(message_id, "Please send the brochure")
        if timestamp is not None:
            body["timestamp"] = int(timestamp.timestamp() * 1000)
        response = await http.post("/webhook/gupshup?token=test-webhook", json=body)
        assert response.status_code == 200
        entries = await outbox(app, settings)
        result = model.history[-1][-1]
        assert isinstance(result, ToolMessage)
        return result.text, [entry for entry in entries if "document" in entry]


@pytest.mark.parametrize("filename", [None, FILENAME])
async def test_brochure_not_available(tmp_path, filename, respx_mock):
    settings = configure(tmp_path, filename=filename)
    assert await request_brochure(settings, "no-brochure") == ("brochure not available", [])


async def test_brochure_dry_run_and_restart_deduplication(tmp_path, respx_mock):
    settings = configure(tmp_path, filename=FILENAME, pdf=PDF)
    status, entries = await request_brochure(settings, "first")
    assert status == "brochure sent"
    document, = entries
    assert document["to"] == PHONE
    assert document["document"] == {
        "type": "file",
        "url": "https://brochures.example.test/files/brochures/Sunrise%20Apartment%20brochure.pdf",
        "filename": FILENAME,
        "caption": "Sunrise Apartment brochure",
    }
    assert await request_brochure(settings, "second") == ("already sent", entries)


async def test_expired_document_window(tmp_path, respx_mock):
    settings = configure(tmp_path, filename=FILENAME, pdf=PDF)
    status, entries = await request_brochure(
        settings, "old-message", timestamp=datetime.now(UTC) - timedelta(hours=25),
    )
    assert "window has closed" in status
    assert entries == []


async def test_failed_delivery_can_be_retried(tmp_path, monkeypatch, respx_mock):
    settings = configure(tmp_path, filename=FILENAME, pdf=PDF)
    original = GupshupClient.send_document

    async def fail(*args, **kwargs):
        raise httpx.ReadTimeout("test failure")

    monkeypatch.setattr(GupshupClient, "send_document", fail)
    status, entries = await request_brochure(settings, "failed")
    assert "Offer details in chat" in status and entries == []
    monkeypatch.setattr(GupshupClient, "send_document", original)
    status, entries = await request_brochure(settings, "retry")
    assert status == "brochure sent" and len(entries) == 1


async def test_only_brochure_files_are_served(tmp_path):
    settings = configure(tmp_path, filename=FILENAME, pdf=PDF)
    (tmp_path / "private.pdf").write_bytes(PDF)
    (settings.brochures_dir / "private.json").write_text("{}", encoding="utf-8")
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        response = await http.get(f"/files/brochures/{FILENAME}")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf" and response.content == PDF
        for path in (
            "/files/units.json", "/files/brochures/private.json",
            "/files/brochures/%2e%2e/private.pdf",
        ):
            assert (await http.get(path)).status_code == 404

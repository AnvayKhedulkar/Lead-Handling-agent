"""Verify Meta Graph API JSON, retries, and dry-run delivery.
Mock HTTP requests and keep outbox fixtures in temporary directories.
"""

import json

import httpx
import pytest
import respx

from app.config import Settings
from app.whatsapp.outbound import WhatsAppClient

RECIPIENT = "15550100200"
ENDPOINT = "https://graph.facebook.com/v23.0/12345/messages"
ENVELOPE = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": RECIPIENT}


@pytest.mark.asyncio
@respx.mock
async def test_text_retries_timeout_and_5xx_and_splits_messages():
    settings = Settings(
        _env_file=None,
        dry_run=False,
        meta_access_token="example-key",
        meta_phone_number_id="12345",
        graph_api_version="v24.0",
    )
    endpoint = respx.post("https://graph.facebook.com/v24.0/12345/messages").mock(
        side_effect=[
            httpx.ReadTimeout("timeout"),
            httpx.Response(503),
            httpx.Response(200),
            httpx.Response(200),
        ]
    )
    async with httpx.AsyncClient() as http:
        await WhatsAppClient(settings, http).send_text(RECIPIENT, "X" * 4000 + "Y")

    assert endpoint.call_count == 4
    for call, text in zip(endpoint.calls, ["X" * 4000] * 3 + ["Y"], strict=True):
        request = call.request
        assert request.headers["Authorization"] == "Bearer example-key"
        assert request.headers["content-type"] == "application/json"
        assert json.loads(request.content) == {**ENVELOPE, "type": "text", "text": {"body": text}}


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@respx.mock
async def test_template_delivery(dry_run, tmp_path):
    settings = Settings(
        _env_file=None, dry_run=dry_run, data_dir=tmp_path, meta_phone_number_id="12345",
    )
    template = {"id": "example-template", "params": ["Test Lead"]}
    async with httpx.AsyncClient() as http:
        if not dry_run:
            endpoint = respx.post(ENDPOINT).respond(200)
        await WhatsAppClient(settings, http).send_template(
            RECIPIENT, template["id"], template["params"]
        )

    if dry_run:
        entry = json.loads(settings.outbox_path.read_text(encoding="utf-8"))
        assert entry["to"] == RECIPIENT
        assert entry["template"] == template
        assert entry["at"]
    else:
        assert endpoint.call_count == 1
        assert json.loads(endpoint.calls.last.request.content) == {
            **ENVELOPE,
            "type": "template",
            "template": {
                "name": "example-template",
                "language": {"code": "en_US"},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": "Test Lead"}]}],
            },
        }
        assert not settings.outbox_path.exists()


@pytest.mark.asyncio
@respx.mock
async def test_document_uses_the_message_endpoint():
    settings = Settings(_env_file=None, dry_run=False, meta_phone_number_id="12345")
    endpoint = respx.post(ENDPOINT).respond(200)
    url = "https://brochures.example.test/files/brochures/sample.pdf"
    async with httpx.AsyncClient() as http:
        await WhatsAppClient(settings, http).send_document(
            RECIPIENT, url, "Sample brochure.pdf", "Sample brochure",
        )
    assert json.loads(endpoint.calls.last.request.content) == {
        **ENVELOPE,
        "type": "document",
        "document": {"link": url, "filename": "Sample brochure.pdf", "caption": "Sample brochure"},
    }

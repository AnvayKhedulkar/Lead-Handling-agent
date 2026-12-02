"""Verify Gupshup form encoding, retries, and dry-run delivery.
Mock HTTP requests and keep outbox fixtures in temporary directories.
"""

import json
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from app.config import Settings
from app.gupshup.outbound import GupshupClient


@pytest.mark.asyncio
@respx.mock
async def test_text_retries_timeout_and_5xx_and_splits_messages():
    settings = Settings(
        _env_file=None,
        dry_run=False,
        gupshup_api_key="example-key",
        gupshup_app_name="example-app",
        gupshup_source_number="15550100100",
    )
    endpoint = respx.post(settings.gupshup_api_url).mock(
        side_effect=[
            httpx.ReadTimeout("timeout"),
            httpx.Response(503),
            httpx.Response(200),
            httpx.Response(200),
        ]
    )
    async with httpx.AsyncClient() as http:
        await GupshupClient(settings, http).send_text("15550100200", "X" * 4000 + "Y")

    assert endpoint.call_count == 4
    for call, text in zip(endpoint.calls, ["X" * 4000] * 3 + ["Y"], strict=True):
        request = call.request
        form = parse_qs(request.content.decode())
        assert request.headers["apikey"] == "example-key"
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        assert form["channel"] == ["whatsapp"]
        assert form["source"] == ["15550100100"]
        assert form["destination"] == ["15550100200"]
        assert form["src.name"] == ["example-app"]
        assert json.loads(form["message"][0]) == {"type": "text", "text": text}


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@respx.mock
async def test_template_delivery(dry_run, tmp_path):
    settings = Settings(_env_file=None, dry_run=dry_run, data_dir=tmp_path)
    template = {"id": "example-template", "params": ["Test Lead"]}
    async with httpx.AsyncClient() as http:
        if not dry_run:
            endpoint = respx.post(settings.gupshup_template_api_url).respond(200)
        await GupshupClient(settings, http).send_template(
            "15550100200", template["id"], template["params"]
        )

    if dry_run:
        entry = json.loads(settings.outbox_path.read_text(encoding="utf-8"))
        assert entry["to"] == "15550100200"
        assert entry["template"] == template
        assert entry["at"]
    else:
        assert endpoint.call_count == 1
        form = parse_qs(endpoint.calls.last.request.content.decode())
        assert json.loads(form["template"][0]) == template
        assert not settings.outbox_path.exists()


@pytest.mark.asyncio
@respx.mock
async def test_document_uses_the_message_endpoint():
    settings = Settings(_env_file=None, dry_run=False)
    endpoint = respx.post(settings.gupshup_api_url).respond(200)
    url = "https://brochures.example.test/files/brochures/sample.pdf"
    async with httpx.AsyncClient() as http:
        await GupshupClient(settings, http).send_document(
            "15550100200", url, "Sample brochure.pdf", "Sample brochure",
        )
    form = parse_qs(endpoint.calls.last.request.content.decode())
    assert form["destination"] == ["15550100200"]
    assert json.loads(form["message"][0]) == {
        "type": "file", "url": url, "filename": "Sample brochure.pdf", "caption": "Sample brochure",
    }

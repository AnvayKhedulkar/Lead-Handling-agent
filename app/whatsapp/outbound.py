"""Send WhatsApp text, templates and documents through the Meta Graph API.
In dry run, record the messages in a local JSONL outbox.
"""

import asyncio
from datetime import UTC, datetime
import json
import logging
from pathlib import Path

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)
MAX_TEXT_LENGTH = 4000
BROCHURE_URL_PATH = "/files/brochures"


def is_brochure_filename(name: str) -> bool:
    return name.lower().endswith(".pdf") and not any(char in name for char in "/\\:\x00")


def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as outbox:
        outbox.write(line + "\n")


class WhatsAppClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self.settings = settings
        self.http = http
        self.outbox_lock = asyncio.Lock()

    async def send_text(self, phone: str, text: str) -> None:
        for start in range(0, max(len(text), 1), MAX_TEXT_LENGTH):
            chunk = text[start:start + MAX_TEXT_LENGTH]
            if self.settings.dry_run:
                await self.record_dry_run(phone, text=chunk)
            else:
                await self._post(phone, "text", {"body": chunk})

    async def send_template(self, phone: str, template_id: str, params: list[str]) -> None:
        if self.settings.dry_run:
            await self.record_dry_run(phone, template={"id": template_id, "params": params})
        else:
            await self._post(
                phone, "template",
                {
                    "name": template_id,
                    "language": {"code": "en_US"},
                    "components": [{
                        "type": "body",
                        "parameters": [{"type": "text", "text": param} for param in params],
                    }],
                },
            )

    async def send_document(
        self, phone: str, url: str, filename: str, caption: str | None = None,
    ) -> None:
        details = {"filename": filename}
        if caption is not None:
            details["caption"] = caption
        if self.settings.dry_run:
            await self.record_dry_run(phone, document={"type": "file", "url": url, **details})
        else:
            await self._post(phone, "document", {"link": url, **details})

    async def record_dry_run(self, recipient: str, **message: object) -> None:
        entry = {"to": recipient, **message, "at": datetime.now(UTC).isoformat()}
        async with self.outbox_lock:
            await asyncio.to_thread(
                _append_line, self.settings.outbox_path, json.dumps(entry, ensure_ascii=False)
            )
        logger.info("Recorded dry-run delivery")

    async def _post(self, phone: str, kind: str, content: dict) -> None:
        url = (
            f"https://graph.facebook.com/{self.settings.graph_api_version}/"
            f"{self.settings.meta_phone_number_id}/messages"
        )
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone,
            "type": kind,
            kind: content,
        }
        token = self.settings.meta_access_token.get_secret_value()
        headers = {"Authorization": f"Bearer {token}"}
        for attempt in range(3):
            try:
                response = await self.http.post(url, json=payload, headers=headers)
                response.raise_for_status()
                return
            except httpx.TimeoutException:
                if attempt == 2:
                    raise
            except httpx.HTTPStatusError as error:
                if attempt == 2 or not error.response.is_server_error:
                    raise
            await asyncio.sleep(0.25 * 2**attempt)

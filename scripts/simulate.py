"""Send local Meta-format test messages from arguments or an interactive prompt.
Show new dry-run replies addressed to the simulated sender.
"""

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time
from uuid import uuid4

import httpx

from app.config import Settings
from app.whatsapp.inbound import webhook_signature

WEBHOOK_URL = "http://localhost:8000/webhook"


def _outbox_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _read_replies(path: Path, offset: int, phone: str) -> tuple[int, list[str]]:
    replies = []
    try:
        with path.open("rb") as outbox:
            outbox.seek(offset)
            while line := outbox.readline():
                # A writer may still be appending the last record.
                if not line.endswith(b"\n"):
                    break
                offset = outbox.tell()
                entry = json.loads(line)
                if entry["to"] == phone and "text" in entry:
                    replies.append(entry["text"])
    except FileNotFoundError:
        pass
    return offset, replies


async def _show_replies(settings: Settings, offset: int, phone: str) -> int:
    loop = asyncio.get_running_loop()
    quiet = min(settings.debounce_seconds, settings.max_debounce_seconds)
    ready_at = loop.time() + quiet
    # A model turn may require several requests when the agent calls tools.
    deadline = ready_at + 35
    last_reply_at = None
    # A burst may yield one merged reply, several chunks, or no reply at all.
    while loop.time() < deadline:
        offset, replies = await asyncio.to_thread(
            _read_replies, settings.outbox_path, offset, phone
        )
        for reply in replies:
            print(reply, flush=True)
        if replies:
            last_reply_at = loop.time()
        if last_reply_at is not None and loop.time() >= max(ready_at, last_reply_at) + 0.2:
            break
        await asyncio.sleep(0.1)
    if last_reply_at is None:
        print("No dry-run reply received.", file=sys.stderr)
    return offset


async def _send(
    http: httpx.AsyncClient, settings: Settings, args: argparse.Namespace, message: str
) -> None:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "contacts": [{"wa_id": args.phone, "profile": {"name": args.name}}],
            "messages": [{
                "from": args.phone,
                "id": str(uuid4()),
                "type": "text",
                "timestamp": str(int(time.time())),
                "text": {"body": message},
            }],
        }}]}],
    }
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    secret = settings.meta_app_secret.get_secret_value()
    if secret:
        headers["X-Hub-Signature-256"] = webhook_signature(body, secret)
    response = await http.post(WEBHOOK_URL, content=body, headers=headers)
    response.raise_for_status()


async def _simulate(args: argparse.Namespace, settings: Settings) -> None:
    path = settings.outbox_path
    offset = await asyncio.to_thread(_outbox_size, path) if settings.dry_run else 0
    async with httpx.AsyncClient(trust_env=False) as http:
        for index, message in enumerate(args.messages):
            if index:
                await asyncio.sleep(0.5)
            await _send(http, settings, args, message)
        if settings.dry_run and args.messages:
            offset = await _show_replies(settings, offset, args.phone)

        while args.chat:
            try:
                message = await asyncio.to_thread(input, "> ")
            except EOFError:
                break
            await _send(http, settings, args, message)
            if settings.dry_run:
                offset = await _show_replies(settings, offset, args.phone)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phone", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--chat", action="store_true")
    parser.add_argument("messages", nargs="*")
    args = parser.parse_args()
    if not args.messages and not args.chat:
        parser.error("provide a message or use --chat")
    try:
        asyncio.run(_simulate(args, Settings()))
    except httpx.HTTPStatusError as error:
        print(f"Webhook returned HTTP {error.response.status_code}.", file=sys.stderr)
        return 1
    except httpx.RequestError:
        print("Could not reach the local webhook on port 8000.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

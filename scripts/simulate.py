"""Send local Gupshup v2 test messages from arguments or an interactive prompt.
Show new dry-run replies addressed to the simulated sender.
"""

import argparse
import asyncio
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx

from app.config import Settings
from app.gupshup.formatting import to_whatsapp
from app.gupshup.outbound import MAX_TEXT_LENGTH

WEBHOOK_URL = "http://localhost:8000/webhook/gupshup"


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


async def _show_replies(path: Path, offset: int, phone: str, expected: int) -> int:
    async with asyncio.timeout(10):
        while expected:
            offset, replies = await asyncio.to_thread(_read_replies, path, offset, phone)
            for reply in replies:
                print(reply, flush=True)
            expected = max(0, expected - len(replies))
            if expected:
                await asyncio.sleep(0.1)
    return offset


async def _send(
    http: httpx.AsyncClient, settings: Settings, args: argparse.Namespace, message: str
) -> int:
    response = await http.post(
        WEBHOOK_URL,
        params={"token": settings.webhook_token.get_secret_value()},
        json={
            "type": "message",
            "payload": {
                "id": str(uuid4()),
                "type": "text",
                "sender": {"phone": args.phone, "name": args.name},
                "payload": {"text": message},
            },
        },
    )
    response.raise_for_status()
    text_length = len(to_whatsapp(message))
    return max(1, (text_length + MAX_TEXT_LENGTH - 1) // MAX_TEXT_LENGTH)


async def _simulate(args: argparse.Namespace, settings: Settings) -> None:
    path = settings.outbox_path
    offset = await asyncio.to_thread(_outbox_size, path) if settings.dry_run else 0
    async with httpx.AsyncClient(trust_env=False) as http:
        expected = 0
        for index, message in enumerate(args.messages):
            if index:
                await asyncio.sleep(0.5)
            expected += await _send(http, settings, args, message)
        if settings.dry_run:
            offset = await _show_replies(path, offset, args.phone, expected)

        while args.chat:
            try:
                message = await asyncio.to_thread(input, "> ")
            except EOFError:
                break
            expected = await _send(http, settings, args, message)
            if settings.dry_run:
                offset = await _show_replies(path, offset, args.phone, expected)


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
    except TimeoutError:
        print("Timed out waiting for the dry-run reply.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

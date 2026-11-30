"""Store processed webhook message IDs in SQLite.
Use the primary key to claim each ID atomically across concurrent requests.
"""

from datetime import UTC, datetime, timedelta

import aiosqlite


async def initialize(db: aiosqlite.Connection) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS processed_messages "
        "(msg_id TEXT PRIMARY KEY, received_at TEXT NOT NULL)"
    )
    cutoff = datetime.now(UTC) - timedelta(days=7)
    await db.execute("DELETE FROM processed_messages WHERE received_at < ?", (cutoff.isoformat(),))


async def claim_message(db: aiosqlite.Connection, message_id: str) -> bool:
    async with db.execute(
        "INSERT INTO processed_messages (msg_id, received_at) VALUES (?, ?) "
        "ON CONFLICT (msg_id) DO NOTHING",
        (message_id, datetime.now(UTC).isoformat()),
    ) as cursor:
        return cursor.rowcount == 1

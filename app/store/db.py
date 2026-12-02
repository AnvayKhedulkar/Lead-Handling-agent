"""Store leads, handoffs, consent and reply history in SQLite.
Use the primary key to claim each inbound ID atomically.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite

OWNER_HANDOFF_COLUMNS = (
    "visit_listing_id", "visit_date", "visit_time", "handoff_reason", "alerted_at",
)
ALERT_COLUMNS = {
    "alert_status": "TEXT CHECK (alert_status IN ('pending', 'sent', 'failed'))",
    "alert_attempts": "INTEGER NOT NULL DEFAULT 0",
    "alert_retry_at": "TEXT",
}


async def initialize(db: aiosqlite.Connection) -> None:
    db.row_factory = aiosqlite.Row
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS leads (
            phone TEXT PRIMARY KEY, name TEXT, intent TEXT, budget TEXT,
            preferred_location TEXT, property_type TEXT, listing_id TEXT,
            timeline TEXT, purpose TEXT, summary TEXT, visit_listing_id TEXT,
            visit_date TEXT, visit_time TEXT, handoff_reason TEXT, alerted_at TEXT, wing TEXT, flat_no TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS handoff (
            phone TEXT PRIMARY KEY, active INTEGER NOT NULL, until TEXT,
            reason TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS processed_messages (
            msg_id TEXT PRIMARY KEY, received_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS optouts (phone TEXT PRIMARY KEY, at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reply_log (phone TEXT NOT NULL, at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS reply_log_phone_at ON reply_log (phone, at);
        CREATE TABLE IF NOT EXISTS sent_documents (
            phone TEXT NOT NULL, project_id TEXT NOT NULL, doc TEXT NOT NULL, at TEXT NOT NULL,
            PRIMARY KEY (phone, project_id)
        );
        """
    )
    # Keep existing lead records and make startup safe after a partial migration.
    columns = {row["name"] for row in await db.execute_fetchall("PRAGMA table_info(leads)")}
    for column in (*OWNER_HANDOFF_COLUMNS, "wing", "flat_no"):
        if column not in columns:
            await db.execute(f"ALTER TABLE leads ADD COLUMN {column} TEXT")
    for column, definition in ALERT_COLUMNS.items():
        if column not in columns:
            await db.execute(f"ALTER TABLE leads ADD COLUMN {column} {definition}")
    now = datetime.now(UTC)
    await db.execute("DELETE FROM processed_messages WHERE received_at < ?",
                     ((now - timedelta(days=7)).isoformat(),))
    await db.execute("DELETE FROM reply_log WHERE at < ?",
                     ((now - timedelta(days=1)).isoformat(),))


async def claim_message(db: aiosqlite.Connection, message_id: str) -> bool:
    async with db.execute(
        "INSERT INTO processed_messages (msg_id, received_at) VALUES (?, ?) "
        "ON CONFLICT (msg_id) DO NOTHING",
        (message_id, datetime.now(UTC).isoformat()),
    ) as cursor:
        return cursor.rowcount == 1


async def set_optout(db: aiosqlite.Connection, phone: str, opted_out: bool) -> None:
    if opted_out:
        await db.execute("INSERT OR REPLACE INTO optouts VALUES (?, ?)",
                         (phone, datetime.now(UTC).isoformat()))
    else:
        await db.execute("DELETE FROM optouts WHERE phone = ?", (phone,))


async def is_opted_out(db: aiosqlite.Connection, phone: str) -> bool:
    rows = await db.execute_fetchall("SELECT 1 FROM optouts WHERE phone = ?", (phone,))
    return bool(rows)


async def start_handoff(
    db: aiosqlite.Connection, phone: str, hours: int, reason: str | None
) -> str:
    now = datetime.now(UTC)
    until = (now + timedelta(hours=hours)).isoformat()
    await db.execute(
        "INSERT INTO handoff (phone, active, until, reason, updated_at) VALUES (?, 1, ?, ?, ?) "
        "ON CONFLICT (phone) DO UPDATE SET active=1, until=excluded.until, "
        "reason=excluded.reason, updated_at=excluded.updated_at",
        (phone, until, reason, now.isoformat()),
    )
    return until


async def release_handoff(db: aiosqlite.Connection, phone: str) -> None:
    await db.execute("UPDATE handoff SET active = 0, updated_at = ? WHERE phone = ?",
                     (datetime.now(UTC).isoformat(), phone))


async def has_active_handoff(db: aiosqlite.Connection, phone: str) -> bool:
    rows = await db.execute_fetchall("SELECT until FROM handoff WHERE phone = ? AND active = 1",
                                    (phone,))
    if not rows:
        return False
    until = rows[0]["until"]
    if until is None:
        return True
    expires = datetime.fromisoformat(until)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if expires > datetime.now(UTC):
        return True
    await release_handoff(db, phone)
    return False


async def count_recent_replies(db: aiosqlite.Connection, phone: str) -> int:
    cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    rows = await db.execute_fetchall("SELECT COUNT(*) FROM reply_log WHERE phone = ? AND at > ?",
                                    (phone, cutoff))
    return rows[0][0]


async def log_reply(db: aiosqlite.Connection, phone: str) -> None:
    await db.execute("INSERT INTO reply_log (phone, at) VALUES (?, ?)",
                     (phone, datetime.now(UTC).isoformat()))


async def recently_sent_document(db: aiosqlite.Connection, phone: str, project_id: str) -> bool:
    cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    rows = await db.execute_fetchall(
        "SELECT 1 FROM sent_documents WHERE phone = ? AND project_id = ? AND at > ?",
        (phone, project_id, cutoff),
    )
    return bool(rows)


async def record_sent_document(
    db: aiosqlite.Connection, phone: str, project_id: str, doc: str,
) -> None:
    await db.execute(
        "INSERT INTO sent_documents (phone, project_id, doc, at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (phone, project_id) DO UPDATE SET doc = excluded.doc, at = excluded.at",
        (phone, project_id, doc, datetime.now(UTC).isoformat()),
    )


async def create_lead(db: aiosqlite.Connection, phone: str, name: str | None) -> bool:
    now = datetime.now(UTC).isoformat()
    async with db.execute(
        "INSERT INTO leads (phone, name, created_at, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (phone) DO NOTHING", (phone, name, now, now)
    ) as cursor:
        return cursor.rowcount == 1


async def upsert_lead(db: aiosqlite.Connection, phone: str, changes: dict[str, str]) -> None:
    # Only allow known column names into the SQL. Bind all customer values.
    columns = [
        field for field in (
            "name", "intent", "budget", "preferred_location", "property_type",
            "listing_id", "timeline", "purpose", "summary", "visit_listing_id", "visit_date",
            "visit_time", "handoff_reason", "wing", "flat_no",
        )
        if field in changes
    ]
    if not columns:
        return
    now = datetime.now(UTC).isoformat()
    names = ", ".join(columns)
    placeholders = ", ".join("?" for _ in columns)
    updates = ", ".join(f"{column} = excluded.{column}" for column in columns)
    await db.execute(
        f"INSERT INTO leads (phone, created_at, updated_at, {names}) "
        f"VALUES (?, ?, ?, {placeholders}) "
        f"ON CONFLICT (phone) DO UPDATE SET updated_at = excluded.updated_at, {updates}",
        (phone, now, now, *(changes[column] for column in columns)),
    )


async def record_owner_handoff(
    data_dir: Path, phone: str, hours: int, reason: str, changes: dict[str, str],
) -> bool:
    # Keep the lead, handoff and alert scheduling in the same transaction.
    async with aiosqlite.connect(data_dir / "app.sqlite") as db:
        await upsert_lead(db, phone, {**changes, "handoff_reason": reason})
        await start_handoff(db, phone, hours, reason)
        now = datetime.now(UTC)
        cutoff = (now - timedelta(hours=hours)).isoformat()
        # Older databases recorded alert attempts. Only a confirmed sent status deduplicates.
        async with db.execute(
            "UPDATE leads SET alert_status = 'pending', alert_attempts = 0, alert_retry_at = ?, "
            "alerted_at = CASE WHEN alert_status IS NOT NULL THEN alerted_at END "
            "WHERE phone = ? AND alert_status IS NOT 'pending' "
            "AND (alert_status IS NOT 'sent' OR alerted_at <= ?)",
            (now.isoformat(), phone, cutoff),
        ) as cursor:
            scheduled = cursor.rowcount == 1
        await db.commit()
        return scheduled


async def next_owner_alert(db: aiosqlite.Connection) -> tuple[str, str] | None:
    rows = await db.execute_fetchall(
        "SELECT phone, alert_retry_at FROM leads WHERE alert_status = 'pending' "
        "ORDER BY alert_retry_at LIMIT 1"
    )
    return (rows[0]["phone"], rows[0]["alert_retry_at"]) if rows else None


async def due_owner_alert(db: aiosqlite.Connection, phone: str) -> tuple[dict, int] | None:
    rows = await db.execute_fetchall(
        "SELECT * FROM leads WHERE phone = ? AND alert_status = 'pending' AND alert_retry_at <= ?",
        (phone, datetime.now(UTC).isoformat()),
    )
    return (_public_lead(rows[0]), rows[0]["alert_attempts"]) if rows else None


async def finish_owner_alert(
    db: aiosqlite.Connection, phone: str, attempts: int, sent: bool, retry_after: int | None,
) -> None:
    now = datetime.now(UTC)
    status = "sent" if sent else "failed"
    retry_at = None
    if retry_after is not None:
        status = "pending"
        retry_at = (now + timedelta(seconds=retry_after)).isoformat()
    await db.execute(
        "UPDATE leads SET alert_status = ?, alert_attempts = ?, alert_retry_at = ?, updated_at = ?, "
        "alerted_at = CASE WHEN ? THEN ? ELSE alerted_at END WHERE phone = ?",
        (status, attempts, retry_at, now.isoformat(), sent, now.isoformat(), phone),
    )


async def discard_new_lead(db: aiosqlite.Connection, phone: str) -> None:
    await db.execute("DELETE FROM leads WHERE phone = ?", (phone,))


async def list_leads(db: aiosqlite.Connection) -> list[dict]:
    rows = await db.execute_fetchall("SELECT * FROM leads ORDER BY created_at DESC, phone")
    return [_public_lead(row) for row in rows]


async def get_lead(db: aiosqlite.Connection, phone: str) -> dict | None:
    rows = await db.execute_fetchall("SELECT * FROM leads WHERE phone = ?", (phone,))
    return _public_lead(rows[0]) if rows else None


def _public_lead(row: aiosqlite.Row) -> dict:
    return {key: row[key] for key in row.keys() if key not in ("alert_attempts", "alert_retry_at")}


async def delete_lead_data(data_dir: Path, phone: str) -> None:
    # Use a dedicated connection so other requests cannot join this transaction.
    checkpoint_path = data_dir / "checkpoints.sqlite"
    async with aiosqlite.connect(data_dir / "app.sqlite", uri=True) as db:
        try:
            if await _has_checkpoints(checkpoint_path, db):
                tables = await db.execute_fetchall(
                    "SELECT name FROM history.sqlite_master WHERE type = 'table' "
                    "AND name IN ('checkpoints', 'writes')"
                )
                for (table,) in tables:
                    await db.execute(f"DELETE FROM history.{table} WHERE thread_id = ?", (phone,))
            await db.execute("DELETE FROM leads WHERE phone = ?", (phone,))
            await db.execute("DELETE FROM handoff WHERE phone = ?", (phone,))
            await db.execute("DELETE FROM sent_documents WHERE phone = ?", (phone,))
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def _has_checkpoints(path: Path, db: aiosqlite.Connection) -> bool:
    # M2 may have no checkpoint file. mode=rw keeps an erase request from creating one.
    uri = path.resolve().as_uri() + "?mode=rw"
    try:
        await db.execute("ATTACH DATABASE ? AS history", (uri,))
    except aiosqlite.OperationalError:
        if path.exists():
            raise
        return False
    return True

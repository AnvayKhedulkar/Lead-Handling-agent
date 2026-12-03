"""Deliver owner handoff alerts by email and WhatsApp.
Keep provider failures isolated and record both channels locally in dry run.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import EmailMessage
import logging

import aiosqlite
import aiosmtplib

from app.agent.state import HandoffReason
from app.whatsapp.outbound import WhatsAppClient
from app.inventory.source import InventoryView
from app.store import db as store

logger = logging.getLogger(__name__)
REASON_LABELS = {"site_visit": "Site visit request", "callback": "Callback request"}
RETRY_DELAYS = (60, 5 * 60, 15 * 60)


class OwnerAlerts:
    def __init__(self, db: aiosqlite.Connection, outbound: WhatsAppClient, inventory: InventoryView) -> None:
        self.db = db
        self.outbound = outbound
        self.settings = outbound.settings
        self.current_inventory = inventory if callable(inventory) else lambda: inventory
        self.wakeup = asyncio.Event()

    async def deliver_due(self, phone: str) -> None:
        # Both the handoff tool and the retry worker hold the same per-phone lock.
        job = await store.due_owner_alert(self.db, phone)
        if job is None:
            return
        lead, attempts = job
        reason = lead["handoff_reason"]
        project_id = lead["visit_listing_id"] if reason == "site_visit" else lead["listing_id"]
        project_name = next((project.project_name for project in self.current_inventory().projects
                             if project.id == project_id), None)
        try:
            sent = await notify_owner(self.outbound, lead, reason, project_name)
        except Exception as error:
            logger.warning("Owner alert attempt failed (%s)", type(error).__name__)
            sent = False
        retry_after = None
        if not sent and attempts < len(RETRY_DELAYS):
            retry_after = RETRY_DELAYS[attempts]
        try:
            await store.finish_owner_alert(self.db, phone, attempts + 1, sent, retry_after)
        finally:
            self.wakeup.set()
        if not sent and retry_after is None:
            logger.error("Owner alert failed after %d attempts", attempts + 1)

    async def run(self, lock_for: Callable[[str], asyncio.Lock]) -> None:
        # SQLite holds the next scheduled attempt, so restarts preserve the retry window.
        while True:
            self.wakeup.clear()
            try:
                job = await store.next_owner_alert(self.db)
                if job is None:
                    await self.wakeup.wait()
                    continue
                phone, retry_at = job
                delay = (datetime.fromisoformat(retry_at) - datetime.now(UTC)).total_seconds()
                if delay > 0:
                    try:
                        await asyncio.wait_for(self.wakeup.wait(), timeout=delay)
                    except TimeoutError:
                        pass
                    continue
                async with lock_for(phone):
                    await self.deliver_due(phone)
            except aiosqlite.Error as error:
                logger.error("Unable to process scheduled owner alert (%s)", type(error).__name__)
                await asyncio.sleep(1)


async def notify_owner(
    outbound: WhatsAppClient, lead: dict, reason: HandoffReason, project: str | None
) -> bool:
    config = outbound.settings
    label = REASON_LABELS[reason]
    name = " ".join((lead["name"] or "").split()) or "Unknown"
    phone = lead["phone"]
    channels = {item.strip().lower() for item in config.alert_channels.split(",")}
    sent = False

    if "email" in channels:
        try:
            subject = f"{label}: {name} ({phone})"
            body = "\n".join(f"{field}: {value or '-'}" for field, value in lead.items())
            if config.dry_run:
                await outbound.record_dry_run(config.alert_email_to, email={
                    "subject": subject, "body": body,
                })
            else:
                await _send_email(outbound, subject, body)
            sent = True
        except Exception as error:
            logger.warning("Owner email alert failed (%s)", type(error).__name__)

    if "whatsapp" in channels:
        preferred = "-"
        if reason == "site_visit":
            preferred = f"{lead['visit_date']} / {lead['visit_time']}"
        summary = " ".join(lead["summary"].split())[:500] or "-"
        flat = []
        if lead.get("wing"):
            flat.append(f"wing {lead['wing']}")
        if lead.get("flat_no"):
            flat.append(f"flat {lead['flat_no']}")
        project_detail = " / ".join(filter(None, [project, ", ".join(flat)])) or "-"
        params = [label, name, phone, project_detail, preferred, summary]
        numbers = [item.strip() for item in config.owner_numbers.split(",") if item.strip()]
        if not numbers or (not config.dry_run and not config.owner_alert_template_id):
            logger.warning("Owner WhatsApp alert requires recipient numbers and a template ID")
            return sent
        for number in dict.fromkeys(numbers):
            try:
                await outbound.send_template(number, config.owner_alert_template_id, params)
                sent = True
            except Exception as error:
                logger.warning("Owner WhatsApp alert failed (%s)", type(error).__name__)
    return sent


async def _send_email(outbound: WhatsAppClient, subject: str, body: str) -> None:
    config = outbound.settings
    if not all((config.smtp_host, config.smtp_user, config.alert_email_to)):
        raise ValueError("SMTP host, user and alert recipient are required")
    message = EmailMessage()
    message["From"] = config.smtp_user
    message["To"] = config.alert_email_to
    message["Subject"] = subject
    message.set_content(body)
    implicit_tls = config.smtp_port == 465
    await aiosmtplib.send(
        message, hostname=config.smtp_host, port=config.smtp_port,
        username=config.smtp_user, password=config.smtp_password.get_secret_value(),
        use_tls=implicit_tls, start_tls=not implicit_tls, timeout=10,
    )

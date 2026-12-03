"""Expose catalog lookup, lead updates and owner handoff as LangGraph tools.
Validate requests before pausing automated replies or sending alerts.
"""

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from pathlib import Path
from urllib.parse import quote, urlsplit
from weakref import WeakValueDictionary
from typing import Annotated, Literal

import aiosqlite
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command

from app.agent.alerts import OwnerAlerts
from app.agent.state import HandoffReason, Intent, LeadState
from app.whatsapp.outbound import BROCHURE_URL_PATH, is_brochure_filename
from app.inventory.search import find_units, format_lakh, get_unit as lookup_unit, summarize_types
from app.inventory.source import InventoryView
from app.store.db import (
    recently_sent_document, record_owner_handoff, record_sent_document, upsert_lead,
)

logger = logging.getLogger(__name__)

ReplyLanguage = Literal["english", "hindi", "marathi", "hinglish"]
ACKNOWLEDGMENTS = {
    "english": ("I've requested the site visit.", "I've requested a callback.",
                "{owner} will contact you on this number to confirm."),
    "hindi": ("साइट विज़िट का अनुरोध दर्ज हो गया है।", "कॉल का अनुरोध दर्ज हो गया है।",
              "पुष्टि के लिए {owner} आपसे इसी नंबर पर संपर्क करेंगे।"),
    "marathi": ("साइट व्हिजिटची विनंती नोंदवली आहे.", "फोन करण्याची विनंती नोंदवली आहे.",
                "पुष्टीसाठी {owner} याच नंबरवर तुमच्याशी संपर्क साधतील."),
    "hinglish": ("Site visit ki request note kar li hai.", "Callback ki request note kar li hai.",
                 "Confirm karne ke liye {owner} isi number par aapse contact karenge."),
}
OWNER_FALLBACKS = {"english": "The owner", "hindi": "मालिक", "marathi": "मालक", "hinglish": "Owner"}


def _rupees(amount: int) -> str:
    digits = str(amount)
    leading, last = digits[:-3], digits[-3:]
    while len(leading) > 2:
        last = f"{leading[-2:]},{last}"
        leading = leading[:-2]
    return "₹" + (f"{leading},{last}" if leading else last)


def _brochure_exists(path: Path) -> bool:
    return path.is_file() and path.resolve().parent == path.parent.resolve()


def build_tools(db: aiosqlite.Connection, inventory: InventoryView, alerts: OwnerAlerts) -> list:
    settings = alerts.settings
    current_inventory = inventory if callable(inventory) else lambda: inventory
    brochure_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    @tool
    def search_listings(
        bhk: int | None = None,
        max_budget_lakh: float | None = None,
        wing: str | None = None,
        query: str | None = None,
    ) -> str:
        """Find unit types by BHK, all-in budget in lakh, wing, or project and location keywords.

        Prices are base → all-in in lakh. Flat-number ranges ending in /100 advance by 100.
        Full range covers every unit in the project. Use project_id only in other tool calls.
        """
        catalog = current_inventory()
        matches = find_units(catalog, bhk, max_budget_lakh, wing, query)
        if matches:
            return summarize_types(catalog, matches, max_budget_lakh=max_budget_lakh)
        cheapest = summarize_types(catalog, catalog.units, limit=1, max_budget_lakh=max_budget_lakh)
        if cheapest:
            return f"No matching listings. Cheapest type in the price sheet:\n{cheapest}"
        return "No matching listings. The price sheet has no flats."

    @tool
    def get_unit(wing: str, flat_no: str) -> str:
        """Look up the full price breakdown and status for one flat by wing and flat number."""
        catalog = current_inventory()
        unit = lookup_unit(catalog, wing, flat_no)
        if unit is None:
            return "Flat not in the price sheet."
        owner = settings.owner_name.strip() or "the owner"
        project = next(project for project in catalog.projects if project.id == unit.project_id)
        lines = [
            f"{project.project_name}, flat {unit.flat_no} in {unit.wing} wing, {unit.bhk}BHK",
            f"Area: {unit.area_sqft} sq ft as per the price sheet",
            f"Base price: {_rupees(unit.base_price)}",
            f"GST: {_rupees(unit.gst)}",
            f"Light and water: {_rupees(unit.light_water)}",
            f"Legal: {_rupees(unit.legal)}",
            f"Maintenance: {_rupees(unit.maintenance)}",
            f"Registration and stamp duty: price sheet shows {_rupees(unit.reg_stamp)}; {owner} will confirm",
            f"Total: {_rupees(unit.total)} ({format_lakh(unit.total)} lakh) as per the price sheet",
            f"Status: {unit.status}",
        ]
        if unit.status == "unknown":
            lines.append(f"Availability is confirmed by {owner}.")
        return "\n".join(lines)

    @tool
    async def send_brochure(project_id: str, state: Annotated[LeadState, InjectedState]) -> str:
        """Send the requested project's brochure to the current WhatsApp customer."""
        project = next((row for row in current_inventory().projects if row.id == project_id), None)
        filename = project.brochure_file if project else None
        if not filename or not is_brochure_filename(filename):
            return "brochure not available"
        phone = state["phone"]
        # Multiple tool calls in one turn can run concurrently even when webhook batches are serialized.
        lock = brochure_locks.setdefault((phone, project_id), asyncio.Lock())
        async with lock:
            try:
                if not await asyncio.to_thread(_brochure_exists, settings.brochures_dir / filename):
                    return "brochure not available"
                if await recently_sent_document(db, phone, project_id):
                    return "already sent"
                last_message = state.get("last_message_at")
                if last_message is None or datetime.now(UTC) - last_message >= timedelta(hours=24):
                    return "The WhatsApp document window has closed. Offer details in chat instead."
                base_url = settings.public_base_url.strip().rstrip("/")
                parsed = urlsplit(base_url)
                if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
                    return "Brochure could not be sent. Offer details in chat instead."
                url = f"{base_url}{BROCHURE_URL_PATH}/{quote(filename)}"
                await alerts.outbound.send_document(
                    phone, url, f"{project.project_name} brochure.pdf",
                    caption=f"{project.project_name} brochure",
                )
                await record_sent_document(db, phone, project_id, filename)
            except Exception as error:
                logger.warning("Brochure delivery failed (%s)", type(error).__name__)
                return "Brochure could not be sent. Offer details in chat instead."
        return "brochure sent"

    @tool
    async def update_lead(
        phone: Annotated[str, InjectedState("phone")],
        tool_call_id: Annotated[str, InjectedToolCallId],
        intent: Intent | None = None,
        budget: str | None = None,
        preferred_location: str | None = None,
        property_type: str | None = None,
        listing_id: str | None = None,
        timeline: str | None = None,
        purpose: str | None = None,
        name: str | None = None,
        visit_listing_id: str | None = None,
        visit_date: str | None = None,
        visit_time: str | None = None,
        wing: str | None = None,
        flat_no: str | None = None,
    ) -> Command:
        """Save newly learned customer requirements and intent. Omit fields that have not changed."""
        fields = {
            "intent": intent, "budget": budget, "preferred_location": preferred_location,
            "property_type": property_type, "listing_id": listing_id, "timeline": timeline,
            "purpose": purpose, "name": name, "visit_listing_id": visit_listing_id,
            "visit_date": visit_date, "visit_time": visit_time, "wing": wing, "flat_no": flat_no,
        }
        changes = {field: value for field, value in fields.items() if value is not None}
        await upsert_lead(db, phone, changes)
        if "name" in changes:
            changes["customer_name"] = changes.pop("name")
        return Command(update={
            **changes,
            "messages": [ToolMessage(content="Lead details saved.", tool_call_id=tool_call_id)],
        })

    @tool
    async def handoff_to_owner(
        reason: HandoffReason,
        summary: str,
        state: Annotated[LeadState, InjectedState],
        tool_call_id: Annotated[str, InjectedToolCallId],
        reply_language: ReplyLanguage = "english",
    ) -> str | Command:
        """Request a site visit after explicit agreement, or a callback after offering a visit.

        Give a factual summary for the owner. Set reply_language for the customer's acknowledgment.
        """
        changes = {"summary": summary}
        if reason == "site_visit":
            project_id = state.get("visit_listing_id")
            visit_date = (state.get("visit_date") or "").strip()
            visit_time = (state.get("visit_time") or "").strip()
            if not all((project_id, visit_date, visit_time)):
                return "Cannot request a visit yet. Ask for the missing project, day or time window."
            if not any(project.id == project_id for project in current_inventory().projects):
                return "Cannot request a visit for that listing ID. Look up the project in search_listings."
            changes.update(visit_listing_id=project_id, visit_date=visit_date, visit_time=visit_time)
        if not any((state.get(field) or "").strip() for field in ("budget", "property_type")):
            return "Cannot request owner follow-up yet. Ask for the customer's budget or property type."

        config = alerts.settings
        phone = state["phone"]
        if await record_owner_handoff(config.data_dir, phone, config.handoff_hours, reason, changes):
            await alerts.deliver_due(phone)

        site_visit, callback, confirm = ACKNOWLEDGMENTS[reply_language]
        owner = config.owner_name.strip() or OWNER_FALLBACKS[reply_language]
        requested = site_visit if reason == "site_visit" else callback
        return Command(update={
            "handed_off": True,
            "messages": [ToolMessage(
                content=f"{requested} {confirm.format(owner=owner)}", tool_call_id=tool_call_id,
            )],
        })

    return [search_listings, get_unit, send_brochure, update_lead, handoff_to_owner]

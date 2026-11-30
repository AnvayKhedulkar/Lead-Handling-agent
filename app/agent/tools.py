"""Expose catalog lookup, lead updates and owner handoff as LangGraph tools.
Validate requests before pausing automated replies or sending alerts.
"""

import json
from typing import Annotated, Literal

import aiosqlite
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command

from app.agent.alerts import OwnerAlerts
from app.agent.state import HandoffReason, Intent, LeadState
from app.store.db import record_owner_handoff, upsert_lead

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


def build_tools(db: aiosqlite.Connection, listings: list[dict], alerts: OwnerAlerts) -> list:

    @tool
    def search_listings(
        location: str | None = None,
        bhk: int | None = None,
        max_budget_lakh: float | None = None,
        query: str | None = None,
    ) -> str:
        """Find up to three catalog listings by location, unit size, budget in lakh, or keywords."""
        matches = []
        for listing in listings:
            if location and location.strip().casefold() not in (
                f"{listing['locality']} {listing['city']}".casefold()
            ):
                continue
            if query:
                searchable = json.dumps(listing, ensure_ascii=False).casefold()
                if any(word not in searchable for word in query.casefold().split()):
                    continue

            # BHK and budget must match the same unit, not two units in one project.
            units = [
                unit for unit in listing["units"]
                if (bhk is None or unit["bhk"] == bhk)
                and (max_budget_lakh is None or unit["price_min_lakh"] <= max_budget_lakh)
            ]
            if units:
                matches.append(json.dumps({**listing, "units": units}, ensure_ascii=False,
                                          separators=(",", ":")))
            if len(matches) == 3:
                break
        return "\n".join(matches) if matches else "No matching listings in the catalog."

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
    ) -> Command:
        """Save newly learned customer requirements and intent. Omit fields that have not changed."""
        fields = {
            "intent": intent, "budget": budget, "preferred_location": preferred_location,
            "property_type": property_type, "listing_id": listing_id, "timeline": timeline,
            "purpose": purpose, "name": name, "visit_listing_id": visit_listing_id,
            "visit_date": visit_date, "visit_time": visit_time,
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
            if project_id not in alerts.projects:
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

    return [search_listings, update_lead, handoff_to_owner]

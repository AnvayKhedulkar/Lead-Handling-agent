"""Expose the listing catalog and lead updates as LangGraph tools.
Keep the M3 sales handoff limited to logging.
"""

import json
import logging
from typing import Annotated

import aiosqlite
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.prebuilt import InjectedState
from langgraph.types import Command

from app.agent.state import Intent
from app.store.db import upsert_lead

logger = logging.getLogger(__name__)


def build_tools(db: aiosqlite.Connection, listings: list[dict]) -> list:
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
    ) -> Command:
        """Save newly learned customer requirements and intent. Omit fields that have not changed."""
        fields = {
            "intent": intent, "budget": budget, "preferred_location": preferred_location,
            "property_type": property_type, "listing_id": listing_id, "timeline": timeline,
            "purpose": purpose, "name": name,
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
    async def handoff_to_sales(summary: str, reason: str, needs_human: bool) -> str:
        """Record an alert or human follow-up request in the M3 development log."""
        # Summaries and reasons may contain customer information.
        logger.info("Sales handoff requested (needs_human=%s)", needs_human)
        return "Request logged locally. Sales was not notified. Do not promise a callback."

    return [search_listings, update_lead, handoff_to_sales]

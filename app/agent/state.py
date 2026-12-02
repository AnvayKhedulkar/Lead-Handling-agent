"""Define conversation state saved by LangGraph for each phone.
Use the same qualification fields as the leads table.
"""

from datetime import datetime
from typing import Literal, NotRequired

from langgraph.graph import MessagesState

Intent = Literal["Unknown", "Low", "Probable", "Interested"]
HandoffReason = Literal["site_visit", "callback"]


class LeadState(MessagesState):
    phone: str
    customer_name: str | None
    intent: Intent
    handed_off: bool
    budget: NotRequired[str]
    preferred_location: NotRequired[str]
    property_type: NotRequired[str]
    listing_id: NotRequired[str]
    timeline: NotRequired[str]
    purpose: NotRequired[str]
    visit_listing_id: NotRequired[str]
    visit_date: NotRequired[str]
    visit_time: NotRequired[str]
    wing: NotRequired[str]
    flat_no: NotRequired[str]
    last_message_at: NotRequired[datetime]

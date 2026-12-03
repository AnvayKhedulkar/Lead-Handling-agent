"""Apply consent, handoff and rate limits before replying to a phone.
Pass supported input to the agent and deliver its reply or a short apology.
"""

import logging
from datetime import datetime

import aiosqlite
from langchain_core.messages import HumanMessage
from langgraph.graph.state import CompiledStateGraph

from app.config import Settings
from app.whatsapp.formatting import to_whatsapp
from app.whatsapp.inbound import InboundMessage
from app.whatsapp.outbound import WhatsAppClient
from app.pipeline.media import TEXT_ONLY, media_text
from app.store import db as store

logger = logging.getLogger(__name__)

PRIVACY_NOTICE = (
    "We store your chat and requirements to help with your property search. "
    "Reply STOP to opt out or DELETE MY DATA to erase."
)
COMMAND_REPLIES = {
    "STOP": "You’re opted out. Reply START to resume messages.",
    "START": "You’re opted in. You can message us again.",
    "DELETE MY DATA": "Your lead data has been deleted.",
}
ERROR_REPLY = "Sorry, something went wrong. Please try again."


class MessageHandler:
    def __init__(
        self, config: Settings, db: aiosqlite.Connection, outbound: WhatsAppClient,
        graph: CompiledStateGraph,
    ) -> None:
        self.config = config
        self.db = db
        self.outbound = outbound
        self.graph = graph

    async def handle_batch(self, phone: str, messages: list[InboundMessage]) -> None:
        pending = []
        for message in messages:
            command = (message.text or "").strip().upper()
            if command in COMMAND_REPLIES:
                # A standalone consent command still applies when it arrives in a burst.
                if pending:
                    await self.handle_message(phone, pending)
                    pending = []
                await self.handle_message(phone, [message], command)
            else:
                pending.append(message)
        if pending:
            await self.handle_message(phone, pending)

    async def handle_message(
        self, phone: str, messages: list[InboundMessage], command: str | None = None
    ) -> None:
        first_contact = False
        try:
            if command:
                await self._apply_command(phone, command)
                reply = COMMAND_REPLIES[command]
            else:
                if await store.is_opted_out(self.db, phone):
                    return
                if await store.has_active_handoff(self.db, phone):
                    logger.info("Ignoring message during active handoff")
                    return
                if await store.count_recent_replies(self.db, phone) >= self.config.max_replies_per_hour:
                    return
                first_contact = await store.create_lead(self.db, phone, messages[0].sender.name)
                text, unsupported = await self._merge_messages(messages)
                latest = max(message.message_at for message in messages)
                reply = await self._agent_reply(phone, text, latest) if text else TEXT_ONLY
                if text and unsupported:
                    reply = f"{TEXT_ONLY}\n{reply}"
            await self._send(phone, reply, first_contact)
        except Exception as error:
            logger.error("Message processing failed (%s)", type(error).__name__)
            try:
                await self._send(phone, ERROR_REPLY, first_contact)
            except Exception as delivery_error:
                logger.error("Fallback delivery failed (%s)", type(delivery_error).__name__)
                if first_contact and not await store.has_active_handoff(self.db, phone):
                    # Let the next successful first-contact reply carry the notice.
                    await store.discard_new_lead(self.db, phone)
                return

        # Commands bypass the limit and do not spend the quota for ordinary replies.
        if not command:
            await store.log_reply(self.db, phone)

    async def _apply_command(self, phone: str, command: str) -> None:
        if command == "DELETE MY DATA":
            await store.delete_lead_data(self.config.data_dir, phone)
        else:
            await store.set_optout(self.db, phone, command == "STOP")

    async def _send(self, phone: str, reply: str, first_contact: bool) -> None:
        if first_contact:
            reply = f"{PRIVACY_NOTICE}\n{reply}"
        await self.outbound.send_text(phone, to_whatsapp(reply))

    async def _agent_reply(self, phone: str, text: str, last_message_at: datetime) -> str:
        lead = await store.get_lead(self.db, phone)
        result = await self.graph.ainvoke(
            {
                "messages": [HumanMessage(content=text)],
                "phone": phone,
                "customer_name": lead["name"],
                "intent": lead["intent"] or "Unknown",
                "handed_off": False,
                "last_message_at": last_message_at,
            },
            config={"configurable": {"thread_id": phone}},
        )
        reply = result["messages"][-1].text.strip()
        if not reply:
            raise ValueError("Agent returned no reply text")
        return reply

    @staticmethod
    async def _merge_messages(messages: list[InboundMessage]) -> tuple[str, bool]:
        parts = []
        unsupported = False
        for message in messages:
            text = message.text
            if text is None:
                text = await media_text(message)
                if text is None:
                    unsupported = True
                    continue
            parts.append(text)
        return "\n".join(parts), unsupported

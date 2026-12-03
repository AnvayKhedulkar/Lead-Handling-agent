"""Translate Meta webhook batches into messages for the existing pipeline.
Keep customer identifiers opaque and ignore delivery status notifications.
"""

from datetime import UTC, datetime
import hmac
import logging

from pydantic import BaseModel, Field, PrivateAttr

logger = logging.getLogger(__name__)


class Sender(BaseModel):
    phone: str = Field(min_length=1)
    name: str | None = None


class MessageContent(BaseModel):
    text: str | None = None
    title: str | None = None
    url: str | None = None


class InboundMessage(BaseModel):
    id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    sender: Sender
    payload: MessageContent = Field(default_factory=MessageContent)
    _message_at: datetime = PrivateAttr(default_factory=lambda: datetime.now(UTC))

    @property
    def message_at(self) -> datetime:
        return self._message_at

    @property
    def text(self) -> str | None:
        if self.type == "text":
            return self.payload.text
        if self.type in {"button_reply", "list_reply"}:
            return self.payload.title
        return None


class MetaMessage(BaseModel):
    sender_id: str = Field(alias="from", min_length=1)
    id: str
    type: str
    timestamp: int | None = None
    text: dict = Field(default_factory=dict)
    interactive: dict = Field(default_factory=dict)
    button: dict = Field(default_factory=dict)


class Contact(BaseModel):
    wa_id: str | None = None
    profile: dict[str, str] = Field(default_factory=dict)


class ChangeValue(BaseModel):
    messages: list[object] = Field(default_factory=list)
    contacts: list[Contact] = Field(default_factory=list)
    statuses: list[object] = Field(default_factory=list)


class Change(BaseModel):
    value: ChangeValue


class Entry(BaseModel):
    changes: list[Change]


class Callback(BaseModel):
    entry: list[Entry]


def webhook_signature(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()


def parse_inbound(body: object) -> list[InboundMessage]:
    messages = []
    for entry in Callback.model_validate(body).entry:
        for change in entry.changes:
            value = change.value
            if value.statuses:
                logger.debug("Ignoring Meta webhook delivery statuses")
            contacts = {contact.wa_id: contact for contact in value.contacts if contact.wa_id}
            for raw_message in value.messages:
                try:
                    message = MetaMessage.model_validate(raw_message)
                    contact = contacts.get(message.sender_id)
                    if contact is None and len(value.messages) == len(value.contacts) == 1:
                        # A single contact can identify a single sender even if the IDs differ.
                        contact = value.contacts[0]
                    messages.append(_to_inbound(message, contact))
                except (ValueError, OverflowError, OSError):
                    logger.warning("Ignoring unparseable Meta webhook message")
    return messages


def _to_inbound(message: MetaMessage, contact: Contact | None) -> InboundMessage:
    kind = message.type
    payload = MessageContent()
    if kind == "text":
        payload = MessageContent(text=message.text.get("body"))
    elif kind == "interactive":
        kind = message.interactive.get("type", kind)
        if not isinstance(kind, str):
            raise ValueError("Invalid interactive reply type")
        if kind in {"button_reply", "list_reply"}:
            reply = message.interactive.get(kind)
            if not isinstance(reply, dict):
                raise ValueError("Invalid interactive reply")
            payload = MessageContent(title=reply.get("title"))
    elif kind == "button":
        kind = "button_reply"
        payload = MessageContent(title=message.button.get("text"))

    sender = Sender(
        phone=(contact.wa_id or message.sender_id) if contact else message.sender_id,
        name=contact.profile.get("name") if contact else None,
    )
    inbound = InboundMessage(id=message.id, type=kind, sender=sender, payload=payload)
    if message.timestamp is not None:
        # Meta sends epoch seconds. Future timestamps must not reopen the reply window.
        sent_at = datetime.fromtimestamp(message.timestamp, tz=UTC)
        inbound._message_at = min(inbound.message_at, sent_at)
    if kind in {"text", "button_reply", "list_reply"} and inbound.text is None:
        raise ValueError("Missing inbound text or reply title")
    return inbound

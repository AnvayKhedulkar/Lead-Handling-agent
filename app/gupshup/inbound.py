"""Parse Gupshup v2 callbacks into the fields the webhook needs.
Ignore provider events before validating message-specific fields.
"""

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field, PrivateAttr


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


class Callback(BaseModel):
    type: str
    payload: object = None
    timestamp: int | None = None


def parse_inbound(body: object) -> InboundMessage | None:
    callback = Callback.model_validate(body)
    if callback.type != "message":
        return None
    message = InboundMessage.model_validate(callback.payload)
    if callback.timestamp is not None:
        # Gupshup v2 reports epoch milliseconds. A delayed callback must not reopen the window.
        try:
            sent_at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=callback.timestamp)
        except OverflowError as error:
            raise ValueError("Invalid inbound timestamp") from error
        message._message_at = min(message._message_at, sent_at)
    if message.type in {"text", "button_reply", "list_reply"} and message.text is None:
        raise ValueError("Missing inbound text or reply title")
    return message

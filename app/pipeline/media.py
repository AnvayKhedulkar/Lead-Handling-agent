"""Resolve inbound media to text when supported.
Audio transcription is reserved for the voice milestone.
"""

from app.whatsapp.inbound import InboundMessage

TEXT_ONLY = "I can only respond to text messages for now."


async def transcribe_audio(url: str | None) -> str | None:
    return None


async def media_text(message: InboundMessage) -> str | None:
    if message.type == "audio":
        return await transcribe_audio(message.payload.url)
    return None

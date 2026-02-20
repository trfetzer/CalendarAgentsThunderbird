"""Transport interface definitions."""

from __future__ import annotations

from typing import Protocol

from .message import Envelope, MessageType


class OutboundAdapter(Protocol):
    async def send(
        self,
        to: str,
        meeting_id: str,
        message_type: MessageType,
        payload: Envelope,
        stream: str | None = None,
    ) -> None:
        ...

    def create_draft(
        self,
        to: str,
        subject: str,
        text_body: str,
        meeting_id: str | None = None,
        message_type: MessageType | None = None,
        payload: Envelope | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
        calendar_ics: bytes | None = None,
        stream: str | None = None,
    ) -> None:
        ...

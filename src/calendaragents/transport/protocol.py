"""Protocol-aware email message builder."""

from __future__ import annotations

import base64
import json
from email.message import EmailMessage

from ..config import AgentConfig
from ..identity.keys import load_signing_key, load_verify_key
from .message import (
    AGENT_PROTOCOL,
    HEADER_MEETING,
    HEADER_PROTOCOL,
    HEADER_PUBKEY,
    HEADER_SIGNATURE,
    HEADER_TYPE,
    Envelope,
    MessageType,
)


class ProtocolMessageBuilder:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._signing_key = load_signing_key(config)
        self._verify_key = load_verify_key(config)

    def _sign_payload(self, payload: bytes) -> str:
        signed = self._signing_key.sign(payload)
        return base64.b64encode(signed).decode()

    def _build_protocol_message(
        self,
        to: str,
        meeting_id: str | None,
        message_type: MessageType | None,
        payload: Envelope | None,
        text_body: str | None,
        subject: str = "Agent scheduling message",
        in_reply_to: str | None = None,
        references: str | None = None,
        from_addr: str | None = None,
        extra_headers: dict[str, str] | None = None,
        attach_payload: bool = True,
    ) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = from_addr or self.config.email
        msg["To"] = to
        msg["Subject"] = subject
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references
        if extra_headers:
            for key, value in extra_headers.items():
                msg[key] = value

        if payload and meeting_id and message_type:
            msg[HEADER_PROTOCOL] = AGENT_PROTOCOL
            msg[HEADER_TYPE] = message_type.value
            msg[HEADER_MEETING] = meeting_id
            body = json.dumps(payload.model_dump(mode="json"))
            signature = self._sign_payload(body.encode())
            msg[HEADER_SIGNATURE] = signature
            msg[HEADER_PUBKEY] = base64.b64encode(self._verify_key.encode()).decode()
            if text_body:
                msg.set_content(text_body)
                if attach_payload:
                    msg.add_attachment(
                        body.encode(),
                        maintype="application",
                        subtype="json",
                        filename="agent-message.json",
                    )
            else:
                if attach_payload:
                    msg.set_content(body, subtype="json")
                else:
                    msg.set_content("")
        else:
            msg.set_content(text_body or "")
        return msg

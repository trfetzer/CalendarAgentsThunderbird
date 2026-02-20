"""Thunderbird native-messaging outbound sender (drafts)."""

from __future__ import annotations

import base64
import json
import socket
import struct
import time
from email.message import EmailMessage
from pathlib import Path

import structlog

from ..config import AgentConfig, ThunderbirdStream
from .message import Envelope, MessageType
from .protocol import ProtocolMessageBuilder

log = structlog.get_logger()


class ThunderbirdNativeSender(ProtocolMessageBuilder):
    """Send drafts to Thunderbird via native messaging bridge."""

    def __init__(self, config: AgentConfig) -> None:
        super().__init__(config)
        self._streams = {stream.name: stream for stream in config.thunderbird.streams}

    async def send(
        self,
        to: str,
        meeting_id: str,
        message_type: MessageType,
        payload: Envelope,
        stream: str | None = None,
    ) -> None:
        log.warning("outbound.native_send_not_supported", stream=stream)
        self.create_draft(
            to=to,
            subject="Agent scheduling message",
            text_body="",
            meeting_id=meeting_id,
            message_type=message_type,
            payload=payload,
            stream=stream,
        )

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
        stream_cfg = self._pick_stream(stream)
        msg = self._build_protocol_message(
            to=to,
            meeting_id=meeting_id,
            message_type=message_type,
            payload=payload,
            text_body=text_body,
            subject=subject,
            in_reply_to=in_reply_to,
            references=references,
            from_addr=stream_cfg.identity_email or self.config.email,
            extra_headers=stream_cfg.header_overrides,
            attach_payload=self.config.draft_attach_protocol_json,
        )
        if calendar_ics:
            msg.add_attachment(
                calendar_ics,
                maintype="text",
                subtype="calendar",
                filename="invite.ics",
                params={"method": "REQUEST", "charset": "UTF-8"},
            )
        payload_data = self._build_native_payload(
            msg=msg,
            stream_cfg=stream_cfg,
            to=to,
            subject=subject,
            text_body=text_body,
            in_reply_to=in_reply_to,
            references=references,
            message_type=message_type,
        )
        self._send_native_payload(payload_data, stream_cfg.name)

    def _pick_stream(self, stream: str | None) -> ThunderbirdStream:
        if stream and stream in self._streams:
            return self._streams[stream]
        if len(self._streams) == 1:
            return next(iter(self._streams.values()))
        if stream:
            log.warning("outbound.unknown_stream", stream=stream)
        raise ValueError("No Thunderbird stream configured for outbound send")

    def _build_native_payload(
        self,
        msg: EmailMessage,
        stream_cfg: ThunderbirdStream,
        to: str,
        subject: str,
        text_body: str,
        in_reply_to: str | None,
        references: str | None,
        message_type: MessageType | None,
    ) -> dict:
        attachments = []
        for part in msg.iter_attachments():
            payload_bytes = part.get_payload(decode=True) or b""
            filename = part.get_filename() or "attachment"
            content_type = part.get_content_type()
            attachments.append(
                {
                    "filename": filename,
                    "contentType": content_type,
                    "dataBase64": base64.b64encode(payload_bytes).decode("ascii"),
                }
            )
        custom_headers = []
        for key, value in msg.items():
            lowered = key.lower()
            if lowered.startswith("x-") and not lowered.startswith("x-mozilla-"):
                custom_headers.append({"name": key, "value": value})
        return {
            "type": "draft",
            "stream": stream_cfg.name,
            "messageType": message_type.value if message_type else None,
            "identityEmail": stream_cfg.identity_email or self.config.email,
            "to": to,
            "subject": subject,
            "plainTextBody": text_body or "",
            "customHeaders": custom_headers,
            "attachments": attachments,
            "inReplyTo": in_reply_to,
            "references": references,
        }

    def _send_native_payload(self, payload: dict, stream_name: str) -> None:
        socket_path = Path(self.config.thunderbird.native_socket_path).expanduser()
        raw = json.dumps(payload).encode("utf-8")
        frame = struct.pack("<I", len(raw)) + raw
        for attempt in range(3):
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(2.0)
                    sock.connect(str(socket_path))
                    sock.sendall(frame)
                log.info("outbound.native_draft_sent", stream=stream_name, socket=str(socket_path))
                return
            except (FileNotFoundError, ConnectionRefusedError) as exc:
                log.warning(
                    "outbound.native_unavailable",
                    stream=stream_name,
                    socket=str(socket_path),
                    error=str(exc),
                    attempt=attempt + 1,
                )
                time.sleep(0.2 * (attempt + 1))
            except OSError as exc:
                log.error(
                    "outbound.native_error",
                    stream=stream_name,
                    socket=str(socket_path),
                    error=str(exc),
                )
                return
        log.error("outbound.native_failed", stream=stream_name, socket=str(socket_path))

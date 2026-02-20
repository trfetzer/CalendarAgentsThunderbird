"""Email transport layer using IMAP IDLE for inbound and SMTP for outbound."""

from __future__ import annotations

import asyncio
import ssl
from datetime import datetime, timedelta, timezone
from typing import Callable, Coroutine, Optional
import hashlib
import structlog
import certifi

import aiosmtplib
from imapclient import IMAPClient

from ..config import AgentConfig
from .message import Envelope, MessageType
from .parse import parse_message
from .protocol import ProtocolMessageBuilder

log = structlog.get_logger()


class OutboundSender(ProtocolMessageBuilder):
    def __init__(self, config: AgentConfig):
        super().__init__(config)
        if not config.smtp_host or not config.app_password or not config.imap_host:
            raise ValueError("IMAP transport requires imap_host, smtp_host, and app_password")
        self._tls_context = ssl.create_default_context(cafile=certifi.where())

    async def send(
        self,
        to: str,
        meeting_id: str,
        message_type: MessageType,
        payload: Envelope,
        stream: str | None = None,
    ) -> None:
        msg = self._build_protocol_message(
            to=to,
            meeting_id=meeting_id,
            message_type=message_type,
            payload=payload,
            text_body=None,
        )
        await aiosmtplib.send(
            msg,
            hostname=self.config.smtp_host,
            port=self.config.smtp_port,
            username=self.config.email,
            password=self.config.app_password.get_secret_value(),
            start_tls=True,
            tls_context=self._tls_context,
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
        msg = self._build_protocol_message(
            to=to,
            meeting_id=meeting_id,
            message_type=message_type,
            payload=payload,
            text_body=text_body,
            subject=subject,
            in_reply_to=in_reply_to,
            references=references,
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
        with IMAPClient(self.config.imap_host, ssl=True, ssl_context=self._tls_context) as client:
            client.login(self.config.email, self.config.app_password.get_secret_value())
            draft_folder = self._find_drafts_folder(client)
            client.append(draft_folder, msg.as_bytes(), flags=[b"\\Draft"])
        log.info("outbound.draft_created", to=to, subject=subject, folder=draft_folder, meeting_id=meeting_id)

    def _find_drafts_folder(self, client: IMAPClient) -> str:
        if self.config.drafts_folder:
            return self.config.drafts_folder
        folders = client.list_folders()
        for flags, _delim, name in folders:
            lowered = name.lower()
            if "draft" in lowered:
                return name
            if any(str(flag).lower() == "\\drafts" for flag in flags):
                return name
        return "Drafts"


class InboundWatcher:
    """Very small IMAP IDLE wrapper. Real implementation should be robust to disconnects."""

    def __init__(self, config: AgentConfig):
        if not config.imap_host or not config.app_password:
            raise ValueError("IMAP transport requires imap_host and app_password")
        self.config = config
        self._ssl_context = ssl.create_default_context(cafile=certifi.where())
        self._last_checked: datetime = datetime.now(timezone.utc) - timedelta(minutes=15)

    async def watch(self, handler: Callable[[bytes, dict], Coroutine[None, None, None]]) -> None:
        """Poll unseen messages matching protocol header and hand raw JSON body + meta to handler."""

        while True:
            try:
                with IMAPClient(self.config.imap_host, ssl=True, ssl_context=self._ssl_context) as client:
                    client.login(self.config.email, self.config.app_password.get_secret_value())
                    if self.config.mailbox_label:
                        client.select_folder(self.config.mailbox_label)
                    else:
                        client.select_folder("INBOX")
                    ids = client.search(["ALL"])
                    ids = sorted(ids)[-50:]
                    fetched = client.fetch(ids, ["RFC822", "INTERNALDATE", "FLAGS", "BODY[HEADER.FIELDS (SUBJECT FROM)]"])

                    cutoff = self._last_checked - timedelta(minutes=2)  # overlap to avoid gaps
                    recent_ids = [
                        mid
                        for mid in sorted(fetched.keys())
                        if fetched[mid].get("INTERNALDATE")
                        and fetched[mid]["INTERNALDATE"].astimezone(timezone.utc) > cutoff
                    ]
                    if not recent_ids:
                        recent_ids = sorted(ids)[-5:]  # fallback newest 5

                    log.debug("inbound.search", count=len(ids), recent=len(recent_ids), cutoff=cutoff.isoformat())

                    for msgid in recent_ids:
                        raw_msg = fetched[msgid][b"RFC822"]
                        meta, body = self._parse_message(raw_msg)
                        meta["INTERNALDATE"] = fetched[msgid].get("INTERNALDATE")
                        header_blob = fetched[msgid].get(b"BODY[HEADER.FIELDS (SUBJECT FROM)]")
                        if header_blob:
                            meta["HEADER_FIELDS"] = header_blob.decode(errors="ignore")
                        meta["STREAM_ID"] = self.config.mailbox_label or "imap"
                        if body is None:
                            log.debug("inbound.skip_no_body", msgid=msgid, meta_preview=meta.get("HEADER_FIELDS"))
                            continue
                        try:
                            log.debug(
                                "inbound.processing",
                                msgid=msgid,
                                internaldate=str(meta.get("INTERNALDATE")),
                                header_preview=meta.get("HEADER_FIELDS", "").replace("\n", " ")[:200],
                            )
                            await handler(body, meta)
                        except Exception as exc:
                            log.warning(
                                "inbound.handler_error",
                                msgid=msgid,
                                error=str(exc),
                                header_preview=meta.get("HEADER_FIELDS", "").replace("\n", " ")[:200],
                            )
                        # Do not mark seen; keep mailbox state unchanged
                self._last_checked = datetime.now(timezone.utc)
                await asyncio.sleep(25)
            except Exception as exc:  # keep daemon alive
                log.warning("inbound.error", error=str(exc))
                await asyncio.sleep(10)

    def _parse_message(self, raw_msg: bytes) -> tuple[dict, Optional[bytes]]:
        return parse_message(raw_msg)

"""Local Thunderbird transport using on-disk mail stores (mbox or maildir)."""

from __future__ import annotations

import asyncio
import mailbox
import os
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Coroutine

import structlog

from ..config import AgentConfig, ThunderbirdStream
from .message import Envelope, MessageType
from .parse import parse_message
from .protocol import ProtocolMessageBuilder

log = structlog.get_logger()


def _resolve_path(profile_path: Path | None, path: Path | None) -> Path | None:
    if path is None:
        return None
    p = Path(path).expanduser()
    if not p.is_absolute() and profile_path:
        p = Path(profile_path).expanduser() / p
    return p


class ThunderbirdOutboundSender(ProtocolMessageBuilder):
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
        stream_cfg = self._pick_stream(stream)
        target = _resolve_path(self.config.thunderbird.profile_path, stream_cfg.outbox_path)
        if target is None:
            log.warning("outbound.missing_outbox", stream=stream_cfg.name)
            target = _resolve_path(self.config.thunderbird.profile_path, stream_cfg.drafts_path)
        if target is None:
            log.error("outbound.no_target", stream=stream_cfg.name)
            return
        msg = self._build_protocol_message(
            to=to,
            meeting_id=meeting_id,
            message_type=message_type,
            payload=payload,
            text_body=None,
            from_addr=stream_cfg.identity_email or self.config.email,
            extra_headers=stream_cfg.header_overrides,
        )
        self._append_message(target, stream_cfg.format, msg)
        log.info("outbound.enqueued", stream=stream_cfg.name, target=str(target), mode="send", to=to)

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
        target = _resolve_path(self.config.thunderbird.profile_path, stream_cfg.drafts_path)
        if target is None:
            log.warning("outbound.missing_drafts", stream=stream_cfg.name)
            target = _resolve_path(self.config.thunderbird.profile_path, stream_cfg.outbox_path)
        if target is None:
            log.error("outbound.no_target", stream=stream_cfg.name)
            return
        extra_headers = dict(stream_cfg.header_overrides or {})
        extra_headers.setdefault("X-Mozilla-Status", "0001")
        extra_headers.setdefault("X-Mozilla-Status2", "00000000")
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
            extra_headers=extra_headers,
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
        self._append_message(target, stream_cfg.format, msg)
        log.info("outbound.draft_created", stream=stream_cfg.name, target=str(target), to=to, subject=subject)

    def _pick_stream(self, stream: str | None) -> ThunderbirdStream:
        if stream and stream in self._streams:
            return self._streams[stream]
        if len(self._streams) == 1:
            return next(iter(self._streams.values()))
        if stream:
            log.warning("outbound.unknown_stream", stream=stream)
        raise ValueError("No Thunderbird stream configured for outbound send")

    def _append_message(self, target: Path, fmt: str, msg: EmailMessage) -> None:
        if fmt == "maildir":
            maildir = mailbox.Maildir(target, create=True)
            maildir.add(msg)
            maildir.close()
            return
        mbox = mailbox.mbox(target, create=True)
        mbox.lock()
        try:
            mbox.add(msg)
            mbox.flush()
        finally:
            mbox.unlock()
            mbox.close()


class ThunderbirdInboundWatcher:
    """Poll local Thunderbird mail stores for new messages."""

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._last_mtime: dict[str, float] = {}
        self._started_at = datetime.now(timezone.utc)

    async def watch(self, handler: Callable[[bytes, dict], Coroutine[None, None, None]]) -> None:
        if not self.config.thunderbird.streams:
            raise ValueError("Thunderbird transport requires at least one stream")
        while True:
            try:
                for stream in self.config.thunderbird.streams:
                    await self._poll_stream(stream, handler)
            except Exception as exc:
                log.warning("inbound.error", error=str(exc))
            await asyncio.sleep(self.config.thunderbird.poll_seconds)

    async def _poll_stream(
        self,
        stream: ThunderbirdStream,
        handler: Callable[[bytes, dict], Coroutine[None, None, None]],
    ) -> None:
        path = _resolve_path(self.config.thunderbird.profile_path, stream.inbox_path)
        if path is None:
            log.warning("inbound.missing_path", stream=stream.name)
            return
        if stream.format == "maildir":
            await self._poll_maildir(stream, path, handler)
        else:
            await self._poll_mbox(stream, path, handler)

    async def _poll_mbox(
        self,
        stream: ThunderbirdStream,
        path: Path,
        handler: Callable[[bytes, dict], Coroutine[None, None, None]],
    ) -> None:
        if not path.exists():
            log.warning("inbound.mbox_missing", stream=stream.name, path=str(path))
            return
        mtime = path.stat().st_mtime
        force_scan = self.config.thunderbird.recent_hours is not None
        if not force_scan and mtime <= self._last_mtime.get(str(path), 0.0):
            return
        mbox = mailbox.mbox(path)
        locked = False
        try:
            try:
                mbox.lock()
                locked = True
            except (mailbox.ExternalClashError, PermissionError, OSError) as exc:
                # Thunderbird may hold the dot lock; for inbound reads we can continue lock-free.
                log.debug(
                    "inbound.mbox_lock_unavailable",
                    stream=stream.name,
                    path=str(path),
                    error=str(exc),
                )
            keys = list(mbox.iterkeys())
            if not keys:
                return
            for key in keys[-self.config.thunderbird.max_messages :]:
                raw_msg = mbox.get_bytes(key)
                await self._dispatch_message(stream, path, raw_msg, mtime, handler)
        finally:
            if locked:
                mbox.unlock()
            mbox.close()
        self._last_mtime[str(path)] = mtime

    async def _poll_maildir(
        self,
        stream: ThunderbirdStream,
        path: Path,
        handler: Callable[[bytes, dict], Coroutine[None, None, None]],
    ) -> None:
        new_dir = path / "new"
        cur_dir = path / "cur"
        if not new_dir.exists() and not cur_dir.exists():
            log.warning("inbound.maildir_missing", stream=stream.name, path=str(path))
            return
        newest = self._dir_mtime(new_dir)
        newest = max(newest, self._dir_mtime(cur_dir))
        force_scan = self.config.thunderbird.recent_hours is not None
        if not force_scan and newest <= self._last_mtime.get(str(path), 0.0):
            return
        files = self._recent_maildir_files(new_dir, cur_dir, self.config.thunderbird.max_messages)
        for file_path, file_mtime in files:
            raw_msg = Path(file_path).read_bytes()
            await self._dispatch_message(stream, path, raw_msg, file_mtime, handler)
        self._last_mtime[str(path)] = newest

    async def _dispatch_message(
        self,
        stream: ThunderbirdStream,
        mailbox_path: Path,
        raw_msg: bytes,
        mtime: float,
        handler: Callable[[bytes, dict], Coroutine[None, None, None]],
    ) -> None:
        meta, body = parse_message(raw_msg)
        if body is None:
            log.debug(
                "inbound.skip_no_body",
                stream=stream.name,
                subject=meta.get("Subject", ""),
                sender=meta.get("From", ""),
            )
            return
        msg_dt = self._message_datetime(meta, mtime)
        cutoff = self._cutoff_time()
        if cutoff and msg_dt < cutoff:
            log.debug(
                "inbound.skip_old",
                stream=stream.name,
                msg_time=msg_dt.isoformat(),
                cutoff=cutoff.isoformat(),
            )
            return
        subject = meta.get("Subject", "")
        sender = meta.get("From", "")
        meta["HEADER_FIELDS"] = f"Subject: {subject}\nFrom: {sender}\n"
        meta["INTERNALDATE"] = msg_dt
        meta["STREAM_ID"] = stream.name
        meta["STREAM_PATH"] = str(mailbox_path)
        await handler(body, meta)

    def _dir_mtime(self, path: Path) -> float:
        try:
            return path.stat().st_mtime
        except FileNotFoundError:
            return 0.0

    def _recent_maildir_files(
        self, new_dir: Path, cur_dir: Path, max_messages: int
    ) -> list[tuple[str, float]]:
        files: list[tuple[str, float]] = []
        for directory in (new_dir, cur_dir):
            if not directory.exists():
                continue
            for entry in os.scandir(directory):
                if not entry.is_file():
                    continue
                try:
                    stat = entry.stat()
                except FileNotFoundError:
                    continue
                files.append((entry.path, stat.st_mtime))
        files.sort(key=lambda pair: pair[1])
        return files[-max_messages:]

    def _cutoff_time(self) -> datetime | None:
        if self.config.thunderbird.recent_hours:
            return datetime.now(timezone.utc) - timedelta(hours=self.config.thunderbird.recent_hours)
        if self.config.thunderbird.ignore_existing:
            return self._started_at
        return None

    def _message_datetime(self, meta: dict, fallback_ts: float) -> datetime:
        value = meta.get("Date") or meta.get("date")
        if value:
            try:
                dt = parsedate_to_datetime(value)
                if dt.tzinfo is None:
                    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
                    dt = dt.replace(tzinfo=local_tz)
                return dt.astimezone(timezone.utc)
            except Exception:
                pass
        return datetime.fromtimestamp(fallback_ts, tz=timezone.utc)

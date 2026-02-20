"""Negotiation logic: trigger detection, calendar-aware slot generation, and draft composition.

This is the core PA engine.  For each inbound email it:
1. Classifies scheduling intent (one LLM call).
2. Looks up real calendar busy-times via CalendarAdapter.
3. Composes a natural, tone-matched reply draft (one LLM call with tone folded in).
4. Handles follow-up replies where the counterparty picks a slot (LLM-assisted matching).
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import httpx
from icalendar import Calendar, Event
import structlog
from pydantic import BaseModel, ValidationError

from ..calendar.adapter import CalendarAdapter
from ..config import AgentConfig, ThunderbirdStream
from ..identity.keys import verify_payload
from ..policy.engine import PolicyEngine
from ..state.store import StateStore
from ..transport.message import (
    Envelope,
    MessageType,
    HEADER_SIGNATURE,
    HEADER_PUBKEY,
    HEADER_PROTOCOL,
    AGENT_PROTOCOL,
    ConstraintSet,
    Commit,
    SlotCandidate,
)
from ..transport.parse import (
    clean_body_text,
    extract_display_name,
    extract_email_address,
    extract_recipients,
    decode_header_value,
)
from ..utils.time import to_epoch_minutes
from ..transport.base import OutboundAdapter

log = structlog.get_logger()


# ---------------------------------------------------------------------------
# Intent result — simplified to essential fields
# ---------------------------------------------------------------------------

class IntentResult(BaseModel):
    is_meeting: bool
    confidence: float = 0.0
    reason: str | None = None
    proposed_times: list[str] = []
    duration_minutes: int | None = None
    requested_start_iso: str | None = None
    requested_timezone: str | None = None
    requested_text: str | None = None
    requested_specific: bool | None = None
    requested_window: str | None = None
    context_summary: str | None = None
    preferred_days: list[str] | None = None


# ---------------------------------------------------------------------------
# Resolved per-stream settings (merges stream overrides with global config)
# ---------------------------------------------------------------------------

class StreamSettings:
    """Resolved settings for a specific stream, with fallback to global config."""

    def __init__(self, config: AgentConfig, stream_id: str | None = None):
        self._config = config
        self._stream: ThunderbirdStream | None = None
        if stream_id and config.transport == "thunderbird":
            for s in config.thunderbird.streams:
                if s.name == stream_id:
                    self._stream = s
                    break

    @property
    def working_hours_start(self) -> int:
        if self._stream and self._stream.working_hours_start is not None:
            return self._stream.working_hours_start
        return self._config.working_hours_start

    @property
    def working_hours_end(self) -> int:
        if self._stream and self._stream.working_hours_end is not None:
            return self._stream.working_hours_end
        return self._config.working_hours_end

    @property
    def working_hours_tz(self) -> str:
        if self._stream and self._stream.working_hours_tz:
            return self._stream.working_hours_tz
        return self._config.working_hours_tz

    @property
    def persona(self) -> str:
        if self._stream and self._stream.persona:
            return self._stream.persona
        return self._config.persona

    @property
    def meeting_title(self) -> str:
        if self._stream and self._stream.meeting_title:
            return self._stream.meeting_title
        return self._config.meeting_title

    @property
    def meeting_location(self) -> str:
        if self._stream and self._stream.meeting_location is not None:
            return self._stream.meeting_location
        return self._config.meeting_location or self._config.zoom_link

    @property
    def meeting_description(self) -> str:
        if self._stream and self._stream.meeting_description is not None:
            return self._stream.meeting_description
        return self._config.meeting_description

    @property
    def default_duration_minutes(self) -> int:
        if self._stream and self._stream.default_duration_minutes is not None:
            return self._stream.default_duration_minutes
        return self._config.default_duration_minutes

    @property
    def identity_email(self) -> str:
        if self._stream and self._stream.identity_email:
            return self._stream.identity_email
        return self._config.email

    @property
    def calendar_paths(self) -> list[str]:
        if self._stream and self._stream.calendar_paths:
            return self._stream.calendar_paths
        return []

    def tzinfo(self):
        tz_str = self.working_hours_tz
        if tz_str and tz_str.lower() != "local":
            try:
                return ZoneInfo(tz_str)
            except Exception:
                pass
        return datetime.now().astimezone().tzinfo or timezone.utc

    def tz_label(self) -> str:
        tz = self.tzinfo()
        return getattr(tz, "key", None) or (tz.tzname(None) if tz else "local")


# ---------------------------------------------------------------------------
# Main engine
# ---------------------------------------------------------------------------

class NegotiationEngine:
    def __init__(
        self,
        config: AgentConfig,
        state: StateStore,
        outbound: OutboundAdapter,
        policy: PolicyEngine,
    ) -> None:
        self.config = config
        self.state = state
        self.outbound = outbound
        self.policy = policy
        self.calendar = self._build_calendar_adapter()

    def _build_calendar_adapter(self) -> CalendarAdapter:
        """Create a CalendarAdapter from config, scanning Thunderbird profile."""
        profile = None
        extra: list[Path] = []
        if self.config.transport == "thunderbird" and self.config.thunderbird.profile_path:
            profile = self.config.thunderbird.profile_path
            # Collect any per-stream calendar paths
            for stream in self.config.thunderbird.streams:
                if stream.calendar_paths:
                    for cp in stream.calendar_paths:
                        p = Path(cp).expanduser()
                        if not p.is_absolute() and profile:
                            p = Path(profile).expanduser() / p
                        extra.append(p)
        return CalendarAdapter(profile_path=profile, extra_ics_paths=extra)

    # ------------------------------------------------------------------
    # Inbound dispatch
    # ------------------------------------------------------------------

    async def handle_incoming(self, raw: bytes, meta: dict) -> None:
        """Dispatch based on message type or classify free-text via Ollama."""

        # Non-protocol messages: classify via LLM
        if meta.get(HEADER_PROTOCOL) != AGENT_PROTOCOL:
            try:
                body_text = raw.decode(errors="ignore")
                body_hash = hashlib.sha256(raw).hexdigest()
                if self.state.message_hash_seen(body_hash) and not self.config.allow_duplicate_drafts:
                    log.debug("trigger.duplicate_skip", header=meta.get("HEADER_FIELDS", "")[:200])
                    return

                # Extract rich context from parsed headers
                sender_name = meta.get("_sender_display_name", "")
                sender_email = meta.get("_sender_email", "")
                recipients = meta.get("_recipients", {})
                is_group = recipients.get("is_group", False) if isinstance(recipients, dict) else False
                cc_list = recipients.get("cc", []) if isinstance(recipients, dict) else []
                stream_id = meta.get("STREAM_ID")

                # Check for follow-up to existing negotiation
                meeting_id_hint = self._extract_meeting_id(body_text)
                if meeting_id_hint:
                    handled = await self._handle_followup_selection(
                        meeting_id_hint, body_text, meta,
                    )
                    if handled:
                        return
                else:
                    thread_ctx = self._find_context_from_thread(meta)
                    if thread_ctx:
                        handled = await self._handle_followup_selection(
                            thread_ctx["meeting_id"], body_text, meta, ctx=thread_ctx,
                        )
                        if handled:
                            return

                # Classify intent
                intent = await self._classify_intent(body_text, meta)
                if intent.is_meeting and intent.confidence >= 0.5:
                    sender = sender_email or self._extract_sender(meta.get("HEADER_FIELDS", ""), meta)
                    request_dt = self._parse_requested_datetime(intent)
                    settings = StreamSettings(self.config, stream_id)
                    meeting = self._build_constraint_set(
                        request_dt=request_dt, settings=settings,
                        requested_window=intent.requested_window,
                    )
                    meeting_id_str = str(meeting.meeting_id)
                    self.state.upsert_meeting(meeting_id_str, state="draft", round=meeting.round)
                    self.state.record_message(meeting_id_str, body_hash, direction="in")
                    await self._send_constraint_set(
                        sender, meeting,
                        intent=intent, meta=meta,
                        request_dt=request_dt,
                        original_body=body_text,
                        sender_name=sender_name,
                        is_group=is_group,
                        cc_list=cc_list,
                        settings=settings,
                    )
                    self.state.record_audit(
                        "trigger.free_text",
                        meeting_id=meeting_id_str,
                        payload=meta.get("HEADER_FIELDS", "")[:200],
                    )
                    log.info(
                        "trigger.free_text",
                        meeting_id=meeting_id_str,
                        to=sender,
                        confidence=intent.confidence,
                        sender_name=sender_name,
                        is_group=is_group,
                    )
                else:
                    log.debug(
                        "trigger.skip",
                        confidence=intent.confidence,
                        reason=intent.reason,
                        header=meta.get("HEADER_FIELDS", "")[:120],
                    )
            except Exception as exc:
                log.warning("trigger.error", error=str(exc), header=meta.get("HEADER_FIELDS", "")[:200])
            return

        # Protocol messages (agent-to-agent)
        try:
            if meta.get(HEADER_SIGNATURE):
                self._verify_signature(raw, meta)
            data = json.loads(raw)
            env = Envelope.model_validate(data)
        except (json.JSONDecodeError, ValidationError):
            return
        except ValueError as exc:
            log.warning("signature.invalid", error=str(exc))
            return

        message_hash = hashlib.sha256(raw).hexdigest()
        meeting_id = str(env.payload.meeting_id)
        self.state.record_message(meeting_id, message_hash, direction="in")
        self.state.record_audit("message.received", meeting_id=meeting_id, payload=env.type.value)

        if env.type == MessageType.CONSTRAINT_SET:
            await self._handle_constraint_set(env)
        elif env.type == MessageType.SLOT_CANDIDATES:
            await self._handle_slot_candidates(env)
        elif env.type == MessageType.VETO:
            await self._handle_veto(env)
        elif env.type == MessageType.COMMIT:
            await self._handle_commit(env)

    # ------------------------------------------------------------------
    # Intent classification (single LLM call)
    # ------------------------------------------------------------------

    async def _classify_intent(self, text: str, meta: dict) -> IntentResult:
        """Classify whether an email is a meeting request using local Ollama."""

        clean = clean_body_text(text)
        header_blob = meta.get("HEADER_FIELDS", "")
        sender_name = meta.get("_sender_display_name", "")
        local_tz = self._local_tzinfo()
        now = datetime.now(local_tz)
        now_local = now.isoformat()

        # Build day-of-week reference so LLM resolves dates correctly
        day_reference = []
        for i in range(14):
            d = now + timedelta(days=i)
            label = "today" if i == 0 else "tomorrow" if i == 1 else ""
            day_reference.append(f"  {d.strftime('%A %Y-%m-%d')}{f' ({label})' if label else ''}")
        day_ref_str = "\n".join(day_reference)

        system = (
            "You are a scheduling intent classifier. Analyze emails to detect meeting requests. "
            "Reply with ONLY a JSON object — no markdown, no explanations."
        )

        prompt = f"""Classify this email as a meeting/scheduling request or not.

RULES:
- is_meeting=true ONLY for explicit scheduling requests ("let's meet", "can we schedule", "what's your availability")
- NOT for: FYIs, status updates, questions about past meetings, newsletters, automated notifications
- confidence: 0.9+ for explicit time+intent, 0.7-0.9 for clear request vague timing, 0.5-0.7 for implied, <0.5 for unlikely
- For specific times, return ISO-8601 in requested_start_iso with timezone offset
- context_summary: what the meeting is about in 6-12 words
- IMPORTANT: Use the day reference below to resolve dates correctly. "next Monday" means the NEXT Monday from today.

CURRENT TIME: {now_local}
TIMEZONE: {local_tz}

DAY REFERENCE (next 14 days):
{day_ref_str}

REQUIRED JSON SCHEMA:
{{
  "is_meeting": boolean,
  "confidence": float 0.0-1.0,
  "reason": "brief explanation (10 words max)",
  "proposed_times": ["time expressions from email"],
  "duration_minutes": int or null,
  "requested_start_iso": "ISO-8601 or null",
  "requested_timezone": "IANA timezone or null",
  "requested_text": "exact quoted time phrase or null",
  "requested_specific": true if date AND time given else false,
  "requested_window": "this week|next week|this month or null",
  "context_summary": "what meeting is about or null",
  "preferred_days": ["Mon","Tue"...] or null
}}

SENDER: {sender_name}
HEADERS:
{header_blob[:800]}

EMAIL BODY:
{clean[:2000]}

JSON:"""

        try:
            data = await self._llm_json(system, prompt, temperature=0.0, max_tokens=1024)
            return IntentResult.model_validate(data)
        except Exception as exc:
            log.warning("classify.error", error=str(exc))
            return IntentResult(is_meeting=False, confidence=0.0, reason="classification error")

    # ------------------------------------------------------------------
    # Constraint set generation (calendar-aware)
    # ------------------------------------------------------------------

    def generate_constraint_set(
        self,
        horizon_hours: int = 72,
        anchor_dt: datetime | None = None,
        settings: StreamSettings | None = None,
    ) -> dict[str, Any]:
        """Generate availability vector, subtracting real calendar busy times."""
        settings = settings or StreamSettings(self.config)
        now = datetime.now(timezone.utc)

        if anchor_dt and anchor_dt.tzinfo:
            delta_hours = int((anchor_dt.astimezone(timezone.utc) - now).total_seconds() // 3600)
            if delta_hours > horizon_hours:
                horizon_hours = delta_hours + 24

        uid_func = getattr(uuid, "uuid7", uuid.uuid4)
        granularity = self.config.granularity_minutes
        tz = settings.tzinfo()
        wh_start = settings.working_hours_start
        wh_end = settings.working_hours_end

        # Build raw working-hours slots
        start = now.replace(minute=0, second=0, microsecond=0)
        raw_slots = []
        for i in range(0, int(horizon_hours * 60), granularity):
            slot_start = start + timedelta(minutes=i)
            slot_local = slot_start.astimezone(tz)
            if wh_start <= slot_local.hour < wh_end and slot_local.weekday() < 5:
                raw_slots.append(to_epoch_minutes(slot_start))

        # Subtract calendar busy times
        start_ts = int(now.timestamp())
        end_ts = int((now + timedelta(hours=horizon_hours)).timestamp())
        busy_mins = self.calendar.busy_minutes(start_ts, end_ts, granularity)
        slots = [m for m in raw_slots if m not in busy_mins]

        log.info(
            "constraint_set.generated",
            raw_slots=len(raw_slots),
            busy_blocked=len(raw_slots) - len(slots),
            available=len(slots),
            horizon_hours=horizon_hours,
        )

        return {
            "meeting_id": str(uid_func()),
            "sender": settings.identity_email,
            "availability_vector": slots,
            "granularity_minutes": granularity,
            "expiry_timestamp": int((now + timedelta(hours=24)).timestamp()),
            "round": 0,
        }

    def _build_constraint_set(
        self,
        request_dt: datetime | None = None,
        settings: StreamSettings | None = None,
        requested_window: str | None = None,
    ) -> ConstraintSet:
        # Extend horizon for "next week" requests so slots are available
        horizon = 72
        if requested_window in ("next week", "this month"):
            horizon = max(horizon, 336)  # 14 days
        payload = self.generate_constraint_set(anchor_dt=request_dt, settings=settings, horizon_hours=horizon)
        return ConstraintSet(**payload)

    # ------------------------------------------------------------------
    # Draft composition (single LLM call with tone folded in)
    # ------------------------------------------------------------------

    async def _send_constraint_set(
        self,
        recipient: str,
        cs: ConstraintSet,
        intent: IntentResult | None = None,
        meta: dict | None = None,
        request_dt: datetime | None = None,
        original_body: str | None = None,
        sender_name: str = "",
        is_group: bool = False,
        cc_list: list[str] | None = None,
        settings: StreamSettings | None = None,
    ) -> None:
        settings = settings or StreamSettings(self.config, meta.get("STREAM_ID") if meta else None)
        env = Envelope(type=MessageType.CONSTRAINT_SET, payload=cs)
        stream_id = meta.get("STREAM_ID") if meta else None

        if self.config.outbound_mode == "draft":
            subject = self._build_reply_subject(meta)
            slot_minutes = self._select_slot_minutes(
                cs, anchor=request_dt,
                requested_window=intent.requested_window if intent else None,
                preferred_days=intent.preferred_days if intent else None,
                settings=settings,
            )
            text_body = await self._compose_reply(
                cs=cs, intent=intent, request_dt=request_dt,
                slot_minutes=slot_minutes, original_body=original_body,
                sender_name=sender_name, is_group=is_group,
                cc_list=cc_list or [], settings=settings,
            )
            in_reply_to, references = self._reply_thread_headers(meta)
            meeting_id_str = str(cs.meeting_id)

            # Determine the proposed slot: if we confirmed a specific time, that's the slot;
            # otherwise it's the first alternative offered
            proposed_slot = None
            requested_works = self._is_slot_available(cs, request_dt) if request_dt else None
            if request_dt and requested_works:
                req_min = int(request_dt.astimezone(timezone.utc).timestamp() // 60)
                proposed_slot = req_min
            elif slot_minutes:
                proposed_slot = slot_minutes[0]

            self.state.save_context(
                meeting_id=meeting_id_str,
                slot_minutes=slot_minutes,
                request_iso=request_dt.isoformat() if request_dt else None,
                timezone_label=settings.tz_label(),
                counterparty=extract_email_address(recipient),
                subject=self._normalize_subject(self._build_reply_subject(meta)),
                stream=stream_id,
                proposed_slot=proposed_slot,
                draft_body=text_body,
            )

            self.outbound.create_draft(
                to=recipient, subject=subject, text_body=text_body,
                meeting_id=meeting_id_str,
                message_type=MessageType.CONSTRAINT_SET,
                payload=env,
                in_reply_to=in_reply_to, references=references,
                calendar_ics=None, stream=stream_id,
            )
            target, mode = self._draft_target_hint(stream_id)
            self.state.record_draft(
                meeting_id=meeting_id_str, subject=subject,
                recipient=recipient, stream=stream_id,
                target=target, mode=mode,
            )
        else:
            await self.outbound.send(
                to=recipient, meeting_id=str(cs.meeting_id),
                message_type=MessageType.CONSTRAINT_SET,
                payload=env, stream=stream_id,
            )

    async def _compose_reply(
        self,
        cs: ConstraintSet,
        intent: IntentResult | None,
        request_dt: datetime | None,
        slot_minutes: list[int],
        original_body: str | None,
        sender_name: str,
        is_group: bool,
        cc_list: list[str],
        settings: StreamSettings,
    ) -> str:
        """Compose a natural scheduling reply in a single LLM call (tone-matched)."""

        tz = settings.tzinfo()
        tz_label = settings.tz_label()
        duration = intent.duration_minutes if intent and intent.duration_minutes else settings.default_duration_minutes

        # Format the requested time naturally
        requested_time_str = None
        requested_works = None
        if request_dt:
            requested_time_str = request_dt.astimezone(tz).strftime("%A at %-I:%M %p").replace(" 0", " ")
            requested_works = self._is_slot_available(cs, request_dt)

        # Format alternative slots naturally
        display_slots = slot_minutes[:4]
        alternatives = self._format_slots_natural(display_slots, duration, tz, tz_label)

        # Build original request summary
        original_summary = ""
        if intent and intent.requested_text:
            original_summary = intent.requested_text.strip()
        elif original_body:
            original_summary = clean_body_text(original_body).split("\n")[0][:120]

        # Group scheduling context
        group_note = ""
        if is_group and cc_list:
            group_note = f"This is a group email with {len(cc_list)} other recipients. Address the group, not just one person."

        # Build the prompt
        system = f"""You write natural scheduling email replies as a personal assistant.
Match the sender's tone from their email. Sound human, not robotic.
Persona preference: {settings.persona}
Keep it under 80 words. Output ONLY the email body — no subject line, no markdown."""

        input_data = {
            "sender_name": sender_name or "there",
            "original_request": original_summary,
            "context": intent.context_summary if intent else None,
            "requested_time": requested_time_str,
            "requested_works": requested_works,
            "requested_specific": intent.requested_specific if intent else None,
            "requested_window": intent.requested_window if intent else None,
            "alternatives": alternatives,
            "timezone": tz_label,
            "duration_minutes": duration,
            "meeting_title": settings.meeting_title,
            "meeting_location": settings.meeting_location if settings.meeting_location else None,
            "group_email": is_group,
        }

        prompt = f"""Write a scheduling reply for this situation:

RULES:
1. If the requested time works: confirm it directly ("Thursday at 2pm works for me")
2. If it doesn't work: say so briefly, then offer 2-3 alternatives
3. If the request is vague ("next week"): offer 2-3 specific options
4. Use the sender's first name naturally (Hi {sender_name or 'there'}, ...)
5. Mention what the meeting is about if context is available
6. Format times naturally: "Thursday at 2pm" not "Thu Feb 12, 02:00 PM"
7. Mention timezone once if offering multiple options
8. If meeting location is provided, mention it
9. End with something like "Let me know what works" or "Does that work?"
{f"10. {group_note}" if group_note else ""}

SITUATION:
{json.dumps(input_data, indent=2, ensure_ascii=False)}

ORIGINAL EMAIL (first 500 chars):
{clean_body_text(original_body or '')[:500]}

Reply:"""

        try:
            content = await self._llm_text(system, prompt, temperature=0.3, max_tokens=200)
            if content and len(content) > 10:
                # Clean up any markdown artifacts
                content = content.strip().replace("```", "").strip()
                # Remove subject line if LLM included one
                lines = content.split("\n")
                if lines and (lines[0].lower().startswith("subject:") or lines[0].lower().startswith("re:")):
                    content = "\n".join(lines[1:]).strip()
                log.info("reply.composed", length=len(content), sender=sender_name)
                return self._append_quoted_original(content, original_body)
        except Exception as exc:
            log.warning("reply.llm_error", error=str(exc))

        # Fallback: construct reply without LLM
        return self._compose_fallback_reply(
            sender_name=sender_name,
            requested_time_str=requested_time_str,
            requested_works=requested_works,
            alternatives=alternatives,
            tz_label=tz_label,
            duration=duration,
            settings=settings,
            intent=intent,
            is_group=is_group,
            original_body=original_body,
        )

    def _compose_fallback_reply(
        self,
        sender_name: str,
        requested_time_str: str | None,
        requested_works: bool | None,
        alternatives: list[str],
        tz_label: str,
        duration: int,
        settings: StreamSettings,
        intent: IntentResult | None,
        is_group: bool,
        original_body: str | None,
    ) -> str:
        """Construct a decent reply without LLM assistance."""
        parts = []
        greeting = f"Hi {sender_name}," if sender_name else "Hi,"
        parts.append(greeting)
        parts.append("")

        addressee = "everyone" if is_group else "you"

        if requested_time_str and requested_works:
            parts.append(f"{requested_time_str} works for me.")
            if intent and intent.context_summary:
                parts.append(f"Looking forward to discussing {intent.context_summary.lower()}.")
        elif requested_time_str and requested_works is False:
            parts.append(f"Unfortunately {requested_time_str} doesn't work for me.")
            if alternatives:
                parts.append(f"Would any of these work for {addressee} instead?")
                for alt in alternatives[:3]:
                    parts.append(f"  • {alt}")
        elif intent and intent.requested_window:
            parts.append(f"Happy to meet {intent.requested_window}. Here are some times that work:")
            for alt in alternatives[:3]:
                parts.append(f"  • {alt}")
        else:
            parts.append("I have availability at these times:")
            for alt in alternatives[:3]:
                parts.append(f"  • {alt}")

        if settings.meeting_location:
            parts.append("")
            parts.append(f"We can meet at: {settings.meeting_location}")

        parts.append("")
        parts.append(f"Let me know what works for {addressee}.")

        result = "\n".join(parts)
        return self._append_quoted_original(result, original_body)

    # ------------------------------------------------------------------
    # Follow-up handling (LLM-assisted slot matching)
    # ------------------------------------------------------------------

    async def _handle_followup_selection(
        self,
        meeting_id: str,
        body_text: str,
        meta: dict,
        ctx: dict | None = None,
    ) -> bool:
        ctx = ctx or self.state.get_context(meeting_id)
        if not ctx:
            return False
        slot_minutes = ctx.get("slot_minutes", [])
        if not slot_minutes:
            return False

        stream_id = (meta or {}).get("STREAM_ID") or (ctx or {}).get("stream")
        settings = StreamSettings(self.config, stream_id)
        tz = settings.tzinfo()
        tz_label = settings.tz_label()
        duration = settings.default_duration_minutes
        proposed_slot = ctx.get("proposed_slot")
        draft_body = ctx.get("draft_body", "")

        # Use LLM to interpret the reply in context of the full conversation thread
        selected = await self._llm_match_slot_with_context(
            body_text, slot_minutes, proposed_slot, draft_body, tz, tz_label, duration,
        )

        if not selected:
            log.debug("followup.no_match", meeting_id=meeting_id)
            return False

        start = datetime.fromtimestamp(selected * 60, tz=timezone.utc).astimezone(tz)
        end = start + timedelta(minutes=duration)
        sender = meta.get("_sender_email") or self._extract_sender(meta.get("HEADER_FIELDS", ""), meta)
        sender_name = meta.get("_sender_display_name", "")
        subject = self._build_reply_subject(meta)
        in_reply_to, references = self._reply_thread_headers(meta)

        # Compose confirmation with thread context
        time_str = start.strftime("%A at %-I:%M %p")
        text_body = f"Hi {sender_name or 'there'},\n\n"
        text_body += f"{time_str} works perfectly. "
        if settings.meeting_location:
            text_body += f"Here's the link: {settings.meeting_location}\n\n"
        else:
            text_body += "I'll send a calendar invite shortly.\n\n"
        text_body += "See you then!"

        # Append the conversation thread for context
        thread_parts = []
        if body_text:
            thread_parts.append(clean_body_text(body_text)[:500])
        if draft_body:
            thread_parts.append(draft_body[:500])
        if thread_parts:
            quoted = "\n".join([f"> {ln}" for part in thread_parts for ln in part.splitlines()[:6] if ln.strip()])
            text_body = f"{text_body}\n\n---\n{quoted}"

        commit_payload = Commit(
            meeting_id=meeting_id,
            final_slot=SlotCandidate(
                slot_id=f"{meeting_id}:{selected}",
                start=int(start.timestamp()),
                end=int(end.timestamp()),
                score=1.0,
            ),
            event_uid=meeting_id,
            hash="",
        )
        calendar_ics = self._build_invite_ics(
            meeting_id=meeting_id, start=start, end=end,
            recipient=sender, settings=settings,
        )
        self.outbound.create_draft(
            to=sender, subject=subject, text_body=text_body,
            meeting_id=meeting_id,
            message_type=MessageType.COMMIT,
            payload=Envelope(type=MessageType.COMMIT, payload=commit_payload),
            in_reply_to=in_reply_to, references=references,
            calendar_ics=calendar_ics, stream=stream_id,
        )
        target, mode = self._draft_target_hint(stream_id)
        self.state.record_draft(
            meeting_id=meeting_id, subject=subject,
            recipient=sender, stream=stream_id,
            target=target, mode=mode,
        )
        self.state.upsert_meeting(meeting_id, state="agreed", round=0)
        self.state.record_audit("meeting.agreed", meeting_id=meeting_id, payload=text_body[:500])
        log.info("followup.agreed", meeting_id=meeting_id, selected=start.isoformat(), sender=sender_name)
        return True

    async def _llm_match_slot_with_context(
        self,
        reply_text: str,
        slot_minutes: list[int],
        proposed_slot: int | None,
        draft_body: str | None,
        tz,
        tz_label: str,
        duration: int,
    ) -> int | None:
        """Use LLM to interpret which slot the reply confirms, with full thread context.

        The proposed_slot is the time that was proposed/confirmed in our previous draft.
        For general acceptances ("ok", "sounds good", "send invite"), the LLM should
        return the proposed_slot as the agreed time.
        """
        if not slot_minutes:
            return None

        # Format the offered slots for the LLM
        options = []
        for i, m in enumerate(slot_minutes[:6]):
            dt = datetime.fromtimestamp(m * 60, tz=timezone.utc).astimezone(tz)
            end_dt = dt + timedelta(minutes=duration)
            marker = " ← PREVIOUSLY PROPOSED" if m == proposed_slot else ""
            options.append(
                f"Option {i+1}: {dt.strftime('%A %b %d at %-I:%M %p')} – "
                f"{end_dt.strftime('%-I:%M %p')} {tz_label} [slot_id={m}]{marker}"
            )

        # Include the proposed slot explicitly if it's not in the options list
        proposed_info = ""
        if proposed_slot and proposed_slot not in slot_minutes[:6]:
            pdt = datetime.fromtimestamp(proposed_slot * 60, tz=timezone.utc).astimezone(tz)
            proposed_info = f"\nPREVIOUSLY PROPOSED TIME: {pdt.strftime('%A %b %d at %-I:%M %p')} {tz_label} [slot_id={proposed_slot}]"

        # Build thread context
        thread_context = ""
        if draft_body:
            thread_context = f"\nOUR PREVIOUS REPLY (what we proposed):\n{draft_body[:600]}"

        system = "You match email replies to offered time slots. Return ONLY a JSON object."
        prompt = f"""CONVERSATION CONTEXT:
{thread_context}

AVAILABLE TIME SLOTS:
{chr(10).join(options)}{proposed_info}

NEW REPLY FROM COUNTERPARTY:
"{clean_body_text(reply_text)[:500]}"

Which slot did they agree to? RULES:
- If they say "ok", "sounds good", "send invite", "that works" → return the PREVIOUSLY PROPOSED slot
- If they mention a specific time → match it to the closest slot
- If they pick by ordinal ("first option", "option 2") → return that option
- If they clearly reject or ask for different times → return null
- IMPORTANT: General acceptance = confirm the previously proposed time, do NOT pick a different slot

Return JSON: {{"selected_slot_id": <integer or null>, "reasoning": "<brief>"}}
"""
        try:
            data = await self._llm_json(system, prompt, temperature=0.0, max_tokens=128)
            slot_id = data.get("selected_slot_id")
            if slot_id is not None:
                slot_id = int(slot_id)
                # Validate: must be either in slot_minutes or the proposed_slot
                if slot_id in slot_minutes or slot_id == proposed_slot:
                    log.info("followup.llm_matched", slot_id=slot_id, proposed=proposed_slot, reasoning=data.get("reasoning", ""))
                    return slot_id
        except Exception as exc:
            log.debug("followup.llm_match_error", error=str(exc))

        # Ultimate fallback: if there's a proposed slot and the reply looks like acceptance, use it
        if proposed_slot:
            clean_reply = clean_body_text(reply_text).lower()
            acceptance_phrases = ["ok", "sounds good", "that works", "send invite", "send a calendar", "perfect", "confirmed", "great"]
            if any(phrase in clean_reply for phrase in acceptance_phrases):
                log.info("followup.acceptance_fallback", proposed=proposed_slot)
                return proposed_slot

        return None

    # ------------------------------------------------------------------
    # Slot selection and formatting
    # ------------------------------------------------------------------

    def _select_slot_minutes(
        self,
        cs: ConstraintSet,
        count: int = 5,
        anchor: datetime | None = None,
        window_minutes: int = 180,
        requested_window: str | None = None,
        preferred_days: list[str] | None = None,
        settings: StreamSettings | None = None,
    ) -> list[int]:
        settings = settings or StreamSettings(self.config)
        now_min = int(datetime.now(timezone.utc).timestamp() // 60)
        all_future = [m for m in cs.availability_vector if m >= now_min]
        slots = list(all_future)
        tz = settings.tzinfo()

        # Apply window filter
        if anchor and anchor.tzinfo:
            target_min = int(anchor.astimezone(timezone.utc).timestamp() // 60)
            slots = [m for m in slots if abs(m - target_min) <= window_minutes]
        elif requested_window == "next week":
            start_nw, end_nw = self._next_week_window(tz)
            slots = [
                m for m in slots
                if start_nw <= datetime.fromtimestamp(m * 60, tz=timezone.utc).astimezone(tz) < end_nw
            ]

        # Apply preferred days filter
        if preferred_days and slots:
            day_map = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}
            allowed = {day_map[d] for d in preferred_days if d in day_map}
            if allowed:
                filtered = [
                    m for m in slots
                    if datetime.fromtimestamp(m * 60, tz=timezone.utc).astimezone(tz).weekday() in allowed
                ]
                # Only apply if it doesn't empty the list
                if filtered:
                    slots = filtered

        # Fallback: if filters emptied the list, relax progressively
        if not slots and all_future:
            log.warning("slots.empty_after_filter", requested_window=requested_window, preferred_days=preferred_days)
            # Try without preferred_days
            if requested_window == "next week":
                start_nw, end_nw = self._next_week_window(tz)
                slots = [
                    m for m in all_future
                    if start_nw <= datetime.fromtimestamp(m * 60, tz=timezone.utc).astimezone(tz) < end_nw
                ]
            # If still empty, just use all future slots
            if not slots:
                slots = all_future

        return slots[:count]

    def _format_slots_natural(
        self,
        slot_minutes: list[int],
        duration: int,
        tz,
        tz_label: str,
    ) -> list[str]:
        """Format slots in natural language: 'Tuesday at 10:00 AM' style."""
        formatted = []
        now = datetime.now(tz)
        for m in slot_minutes:
            start = datetime.fromtimestamp(m * 60, tz=timezone.utc).astimezone(tz)
            end = start + timedelta(minutes=duration)

            # Use relative day names when close
            days_away = (start.date() - now.date()).days
            if days_away == 0:
                day_str = "Today"
            elif days_away == 1:
                day_str = "Tomorrow"
            elif days_away < 7:
                day_str = start.strftime("%A")  # "Tuesday"
            else:
                day_str = start.strftime("%A %b %-d")  # "Tuesday Feb 18"

            time_str = start.strftime("%-I:%M %p").replace(":00 ", " ")  # "10 AM" or "10:30 AM"
            end_str = end.strftime("%-I:%M %p").replace(":00 ", " ")

            formatted.append(f"{day_str} at {time_str}–{end_str} {tz_label}")
        return formatted

    # ------------------------------------------------------------------
    # LLM helpers
    # ------------------------------------------------------------------

    async def _llm_json(self, system: str, prompt: str, temperature: float = 0.0, max_tokens: int = 1024) -> dict:
        """Make an Ollama chat call expecting JSON response."""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.config.ollama.endpoint}/api/chat",
                json={
                    "model": self.config.ollama.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                    "stream": False,
                    "format": "json",
                    "options": {"temperature": temperature, "seed": 7, "num_predict": max_tokens},
                },
                timeout=120,
            )
            resp.raise_for_status()
            payload = resp.json()
            raw = ""
            if isinstance(payload, dict):
                if "message" in payload and isinstance(payload["message"], dict):
                    raw = payload["message"].get("content", "")
                else:
                    raw = payload.get("response", "")
            if not raw:
                raise ValueError("empty LLM response")
            raw_str = raw.strip()
            if not raw_str.startswith("{"):
                start = raw_str.find("{")
                end = raw_str.rfind("}")
                if start != -1 and end != -1 and end > start:
                    raw_str = raw_str[start:end + 1]
            return json.loads(raw_str)

    async def _llm_text(self, system: str, prompt: str, temperature: float = 0.3, max_tokens: int = 200) -> str:
        """Make an Ollama chat call expecting plain text response."""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self.config.ollama.endpoint}/api/chat",
                json={
                    "model": self.config.ollama.model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                    "stream": False,
                    "options": {"temperature": temperature, "num_predict": max_tokens},
                },
                timeout=60,
            )
            resp.raise_for_status()
            payload = resp.json()
            content = ""
            if "message" in payload and isinstance(payload["message"], dict):
                content = payload["message"].get("content", "")
            else:
                content = payload.get("response", "")
            return content.strip() if content else ""

    # ------------------------------------------------------------------
    # Protocol message handlers (stubs for future agent-to-agent)
    # ------------------------------------------------------------------

    async def _handle_constraint_set(self, env: Envelope) -> None:
        log.info("constraint.received", meeting=str(env.payload.meeting_id))

    async def _handle_slot_candidates(self, env: Envelope) -> None:
        log.info("slots.received", meeting=str(env.payload.meeting_id))

    async def _handle_veto(self, env: Envelope) -> None:
        log.info("veto.received", meeting=str(env.payload.meeting_id))

    async def _handle_commit(self, env: Envelope) -> None:
        log.info("commit.received", meeting=str(env.payload.meeting_id))

    # ------------------------------------------------------------------
    # Utility methods
    # ------------------------------------------------------------------

    def _verify_signature(self, raw: bytes, meta: dict) -> None:
        sig = meta.get(HEADER_SIGNATURE)
        pub = meta.get(HEADER_PUBKEY)
        if not sig or not pub:
            raise ValueError("missing signature or pubkey")
        pub_bytes = base64.b64decode(pub)
        verify_payload(pub_bytes, sig, expected_payload=raw)

    def _extract_sender(self, header_blob: str, meta: dict) -> str:
        headers = meta if isinstance(meta, dict) else {}
        sender = headers.get("From")
        if sender:
            return sender
        for line in header_blob.splitlines():
            if line.lower().startswith("from:"):
                return line.split(":", 1)[1].strip()
        return self.config.email

    def _normalize_subject(self, subject: str | None) -> str:
        if not subject:
            return ""
        sub = subject.strip()
        sub = re.sub(r"^(re:|fwd:)\s*", "", sub, flags=re.I)
        return " ".join(sub.split())

    def _find_context_from_thread(self, meta: dict | None) -> dict | None:
        if not meta:
            return None
        subj = self._normalize_subject(self._build_reply_subject(meta))
        sender = extract_email_address(self._extract_sender(meta.get("HEADER_FIELDS", ""), meta))
        if not subj or not sender:
            return None
        stream_id = meta.get("STREAM_ID")
        return self.state.find_context_by_thread(sender, subj, stream=stream_id)

    def _draft_target_hint(self, stream_id: str | None) -> tuple[str | None, str | None]:
        if self.config.transport != "thunderbird":
            return (self.config.drafts_folder or "Drafts", "imap")
        tb = self.config.thunderbird
        if tb.use_native_messaging:
            return ("Thunderbird Drafts (native)", "native")
        stream_cfg = None
        if stream_id:
            for stream in tb.streams:
                if stream.name == stream_id:
                    stream_cfg = stream
                    break
        if stream_cfg is None and tb.streams:
            stream_cfg = tb.streams[0]
        if not stream_cfg or not stream_cfg.drafts_path:
            return (None, "local")
        target = Path(stream_cfg.drafts_path).expanduser()
        if not target.is_absolute() and tb.profile_path:
            target = Path(tb.profile_path).expanduser() / target
        return (str(target), "local")

    def _parse_requested_datetime(self, intent: IntentResult) -> datetime | None:
        if not intent or not intent.requested_start_iso:
            return None
        try:
            dt = datetime.fromisoformat(intent.requested_start_iso)
        except Exception:
            return None
        if dt.tzinfo is None:
            tz = None
            if intent.requested_timezone:
                try:
                    tz = ZoneInfo(intent.requested_timezone)
                except Exception:
                    tz = None
            if tz is None:
                tz = self._local_tzinfo()
            dt = dt.replace(tzinfo=tz)
        return dt

    def _is_slot_available(self, cs: ConstraintSet, request_dt: datetime | None) -> bool:
        if not request_dt or not request_dt.tzinfo:
            return False
        req_min = int(request_dt.astimezone(timezone.utc).timestamp() // 60)
        if req_min in set(cs.availability_vector):
            return True
        # Off-grid: accept if within working hours and in the availability window
        local = request_dt.astimezone(self._local_tzinfo())
        if local.weekday() >= 5:
            return False
        if not (self.config.working_hours_start <= local.hour < self.config.working_hours_end):
            return False
        if not cs.availability_vector:
            return False
        min_min = min(cs.availability_vector)
        max_min = max(cs.availability_vector)
        return min_min <= req_min <= max_min

    def _local_tzinfo(self):
        if self.config.working_hours_tz and self.config.working_hours_tz.lower() != "local":
            try:
                return ZoneInfo(self.config.working_hours_tz)
            except Exception:
                pass
        return datetime.now().astimezone().tzinfo or timezone.utc

    def _match_time_in_reply(self, text: str, slot_minutes: list[int], tz) -> int | None:
        """Fast regex-based time matching for follow-up replies."""
        matches = re.findall(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", text, flags=re.I)
        if not matches:
            return None
        for hour_str, minute_str, ampm in matches:
            hour = int(hour_str)
            minute = int(minute_str or 0)
            if ampm:
                ampm = ampm.lower()
                if ampm == "pm" and hour < 12:
                    hour += 12
                if ampm == "am" and hour == 12:
                    hour = 0
            for slot in slot_minutes:
                dt = datetime.fromtimestamp(slot * 60, tz=timezone.utc).astimezone(tz)
                if dt.hour == hour and dt.minute == minute:
                    return slot
        return None

    def _next_week_window(self, tz) -> tuple[datetime, datetime]:
        now = datetime.now(tz)
        delta_days = (now.weekday() - 0) % 7  # Monday start
        current_week_start = (now - timedelta(days=delta_days)).replace(hour=0, minute=0, second=0, microsecond=0)
        next_week_start = current_week_start + timedelta(days=7)
        next_week_end = next_week_start + timedelta(days=7)
        return next_week_start, next_week_end

    def _reply_thread_headers(self, meta: dict | None) -> tuple[str | None, str | None]:
        if not meta:
            return None, None
        message_id = self._sanitize_header_value(self._get_header(meta, "Message-ID"))
        references = self._sanitize_header_value(self._get_header(meta, "References"))
        if message_id and references:
            references = f"{references} {message_id}"
        elif message_id:
            references = message_id
        return message_id, references

    def _build_reply_subject(self, meta: dict | None) -> str:
        subject = self._get_header(meta, "Subject") if meta else None
        if not subject:
            return "Scheduling options"
        decoded = self._sanitize_header_value(decode_header_value(subject)) or "Scheduling options"
        if decoded.lower().startswith("re:"):
            return decoded
        return f"Re: {decoded}"

    def _build_invite_ics(
        self,
        meeting_id: str,
        start: datetime,
        end: datetime,
        recipient: str,
        settings: StreamSettings | None = None,
    ) -> bytes:
        settings = settings or StreamSettings(self.config)
        cal = Calendar()
        cal.add("prodid", "-//Calendar//EN")
        cal.add("version", "2.0")
        cal.add("method", "REQUEST")
        event = Event()
        event.add("uid", meeting_id)
        event.add("summary", settings.meeting_title)
        event.add("dtstart", start)
        event.add("dtend", end)
        event.add("dtstamp", datetime.now(timezone.utc))
        location = settings.meeting_location
        if location:
            event.add("location", location)
        if settings.meeting_description:
            event.add("description", settings.meeting_description)
        event.add("organizer", f"mailto:{settings.identity_email}")
        event.add("attendee", f"mailto:{extract_email_address(recipient)}")
        cal.add_component(event)
        return cal.to_ical()

    def _sanitize_header_value(self, value: str | None) -> str | None:
        if not value:
            return None
        cleaned = value.replace("\r", " ").replace("\n", " ").strip()
        return " ".join(cleaned.split())

    def _get_header(self, meta: dict, name: str) -> str | None:
        for key, value in meta.items():
            if key.lower() == name.lower():
                return value
        return None

    def _extract_meeting_id(self, text: str) -> str | None:
        match = re.search(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", text)
        return match.group(0) if match else None

    def _append_quoted_original(self, reply: str, original_body: str | None, max_lines: int = 6) -> str:
        """Append a short quoted excerpt of the original email for threading context."""
        if not original_body:
            return reply
        cleaned = clean_body_text(original_body)
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()][:max_lines]
        if not lines:
            return reply
        quoted = "\n".join([f"> {ln}" for ln in lines])
        return f"{reply}\n\n---\n{quoted}"

    def leader_index(self, participants: Iterable[str], meeting_id: str, round: int) -> int:
        joined = meeting_id + "".join(sorted(participants)) + str(round)
        digest = hashlib.sha256(joined.encode()).hexdigest()
        return int(digest, 16) % len(list(participants))

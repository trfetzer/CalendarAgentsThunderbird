"""Wire-format definitions for agent messages."""

from __future__ import annotations

from enum import Enum
from uuid import UUID

from pydantic import BaseModel, Field


AGENT_PROTOCOL = "sched/1"
HEADER_PROTOCOL = "X-Agent-Protocol"
HEADER_TYPE = "X-Agent-Message-Type"
HEADER_MEETING = "X-Meeting-ID"
HEADER_SIGNATURE = "X-Agent-Signature"
HEADER_PUBKEY = "X-Agent-PubKey"


class MessageType(str, Enum):
    CONSTRAINT_SET = "CONSTRAINT_SET"
    SLOT_CANDIDATES = "SLOT_CANDIDATES"
    VETO = "VETO"
    COMMIT = "COMMIT"


class ConstraintSet(BaseModel):
    meeting_id: str
    sender: str
    availability_vector: list[int] = Field(..., description="Minutes since epoch for available slots")
    granularity_minutes: int
    preferences: dict | None = None
    expiry_timestamp: int
    round: int


class SlotCandidate(BaseModel):
    slot_id: str
    start: int
    end: int
    score: float


class SlotCandidates(BaseModel):
    meeting_id: UUID
    ranked_slots: list[SlotCandidate]
    scoring_method: str
    round: int


class Veto(BaseModel):
    meeting_id: UUID
    slot_id: str
    reason_code: str


class Commit(BaseModel):
    meeting_id: UUID
    final_slot: SlotCandidate
    event_uid: str
    hash: str


class Envelope(BaseModel):
    """Top-level envelope for JSON body."""

    type: MessageType
    payload: ConstraintSet | SlotCandidates | Veto | Commit


__all__ = [
    "AGENT_PROTOCOL",
    "HEADER_PROTOCOL",
    "HEADER_TYPE",
    "HEADER_MEETING",
    "MessageType",
    "ConstraintSet",
    "SlotCandidates",
    "Veto",
    "Commit",
    "Envelope",
]

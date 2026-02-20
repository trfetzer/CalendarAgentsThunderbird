"""Configuration models and loader utilities."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr


class GmailSettings(BaseModel):
    imap_host: str = Field(..., description="IMAP server hostname")
    smtp_host: str = Field(..., description="SMTP server hostname")
    app_password: SecretStr = Field(..., description="App password")
    imap_port: int = Field(993, description="IMAPS port")
    smtp_port: int = Field(587, description="SMTPS (STARTTLS) port")
    label: str | None = Field(None, description="Optional Gmail label to scope traffic")


class OllamaSettings(BaseModel):
    endpoint: str = Field("http://localhost:11434", description="Local Ollama endpoint")
    model: str = Field("llama3:8b", description="Model to use for intent detection")
    temperature: float = Field(0.1, ge=0.0, le=1.0)


class PolicyDefaults(BaseModel):
    auto_negotiate: bool = Field(True, description="Allow agent-led negotiation")
    auto_commit: bool = Field(False, description="Allow commit without UI approval")
    external_commit_requires_ui: bool = Field(True)
    unknown_sender_autonomy: bool = Field(False)
    veto_timeout_seconds: int = Field(600)
    max_duration_minutes: int = Field(120)


class ThunderbirdStream(BaseModel):
    name: str = Field(..., description="Stream identifier for routing and logging")
    inbox_path: Path = Field(..., description="Mailbox path to watch (mbox file or maildir dir)")
    drafts_path: Path | None = Field(None, description="Drafts mailbox path for outbound drafts")
    outbox_path: Path | None = Field(None, description="Outbox mailbox path for outbound send mode")
    format: Literal["mbox", "maildir"] = Field("mbox", description="Mailbox storage format")
    identity_email: str | None = Field(None, description="Override From address for this stream")
    header_overrides: dict[str, str] | None = Field(
        None, description="Extra headers for drafts (e.g., Thunderbird identity keys)"
    )
    # Per-stream overrides (fall back to global AgentConfig defaults if None)
    working_hours_start: int | None = Field(None, ge=0, le=23, description="Override working hours start")
    working_hours_end: int | None = Field(None, ge=0, le=23, description="Override working hours end")
    working_hours_tz: str | None = Field(None, description="Override IANA timezone for this stream")
    persona: str | None = Field(None, description="Override persona: concise|warm|friendly")
    meeting_title: str | None = Field(None, description="Override default meeting title")
    meeting_location: str | None = Field(None, description="Override default meeting location/link")
    meeting_description: str | None = Field(None, description="Override default meeting description")
    default_duration_minutes: int | None = Field(None, ge=15, le=240, description="Override default duration")
    calendar_paths: list[str] | None = Field(
        None, description="Paths to ICS calendar files (relative to profile or absolute)"
    )


class ThunderbirdSettings(BaseModel):
    profile_path: Path | None = Field(None, description="Thunderbird profile root path")
    streams: list[ThunderbirdStream] = Field(default_factory=list)
    poll_seconds: int = Field(25, ge=5, le=300)
    max_messages: int = Field(50, ge=1, le=500)
    recent_hours: int | None = Field(
        None, ge=1, le=720, description="Only process messages newer than this window (hours)"
    )
    ignore_existing: bool = Field(
        True, description="Skip messages older than watcher start when recent_hours is unset"
    )
    use_native_messaging: bool = Field(
        False, description="Use Thunderbird native messaging bridge for draft creation"
    )
    native_socket_path: Path = Field(
        Path("/tmp/calendaragents_thunderbird.sock"),
        description="Unix socket path for native messaging bridge",
    )


class AgentConfig(BaseModel):
    email: str = Field(..., description="Agent email identity")
    transport: Literal["imap", "thunderbird"] = Field("imap", description="Inbound/outbound transport")
    imap_host: str | None = Field(None, description="IMAP host (duplicate for quick CLI prompts)")
    smtp_host: str | None = Field(None, description="SMTP host (duplicate for quick CLI prompts)")
    app_password: SecretStr | None = Field(None, description="Gmail app password")
    imap_port: int = Field(993, description="IMAPS port")
    smtp_port: int = Field(587, description="SMTPS (STARTTLS) port")
    mailbox_label: str | None = Field(None, description="Optional Gmail label to scope traffic")
    drafts_folder: str | None = Field(None, description="Optional drafts folder override")
    outbound_mode: str = Field("draft", description="Outbound mode: 'send' or 'draft'")
    meeting_title: str = Field("Meeting", description="Default meeting title")
    meeting_location: str = Field("", description="Default meeting location or link (Zoom/Meet)")
    zoom_link: str = Field("", description="Default Zoom link to use when meeting_location is empty")
    meeting_description: str = Field("", description="Default meeting description")
    default_duration_minutes: int = Field(30, ge=15, le=240)
    persona: str = Field("concise", description="Response persona: concise|warm|friendly")
    allow_duplicate_drafts: bool = Field(
        False, description="Process duplicate inbound messages (testing only)"
    )
    draft_attach_protocol_json: bool = Field(
        True, description="Attach agent JSON payloads to drafts"
    )
    working_hours_tz: str = Field("local", description="IANA timezone for availability (or 'local')")
    working_hours_start: int = Field(9, ge=0, le=23)
    working_hours_end: int = Field(18, ge=0, le=23)
    granularity_minutes: int = Field(30, ge=5, le=120)
    policy: PolicyDefaults = Field(default_factory=PolicyDefaults)
    state_path: Path = Field(Path("state/agent.db"), description="SQLite state store")
    key_path: Path = Field(Path("state/agent.key"), description="Private signing key")
    pubkey_path: Path = Field(Path("state/agent.pub"), description="Public key")
    debug_ui: bool = Field(False, description="Enable Flask debug mode")
    ollama: OllamaSettings = Field(default_factory=OllamaSettings)
    thunderbird: ThunderbirdSettings = Field(default_factory=ThunderbirdSettings)

    def model_dump_yaml(self) -> str:
        import yaml

        return yaml.safe_dump(self.model_dump(mode="json", exclude_none=True), sort_keys=False)


def load_config(path: Path) -> AgentConfig:
    import yaml

    data = yaml.safe_load(path.read_text())
    return AgentConfig(**data)


def save_config(path: Path, config: AgentConfig) -> None:
    path.write_text(config.model_dump_yaml())

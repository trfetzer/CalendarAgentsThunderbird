"""Transport factory for selecting IMAP/SMTP or local Thunderbird backends."""

from __future__ import annotations

from ..config import AgentConfig
from .email_client import InboundWatcher as ImapInboundWatcher
from .email_client import OutboundSender as ImapOutboundSender
from .thunderbird_local import ThunderbirdInboundWatcher, ThunderbirdOutboundSender
from .thunderbird_native import ThunderbirdNativeSender


def build_transports(config: AgentConfig):
    if config.transport == "thunderbird":
        if not config.thunderbird.streams:
            raise ValueError("Thunderbird transport requires at least one stream")
        inbound = ThunderbirdInboundWatcher(config)
        if config.thunderbird.use_native_messaging:
            outbound = ThunderbirdNativeSender(config)
        else:
            outbound = ThunderbirdOutboundSender(config)
        return inbound, outbound
    if not config.imap_host or not config.smtp_host or not config.app_password:
        raise ValueError("IMAP transport requires imap_host, smtp_host, and app_password")
    inbound = ImapInboundWatcher(config)
    outbound = ImapOutboundSender(config)
    return inbound, outbound

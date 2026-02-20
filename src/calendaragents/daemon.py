"""Agent daemon orchestrating transport, negotiation, and policy enforcement."""

from __future__ import annotations

import asyncio
import structlog

from .config import AgentConfig
from .identity.keys import ensure_agent_keys
from .negotiation.engine import NegotiationEngine
from .policy.engine import PolicyEngine
from .state.store import StateStore
from .transport.factory import build_transports

log = structlog.get_logger()


class AgentDaemon:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.state = StateStore(config.state_path)
        self.policy = PolicyEngine(config.policy)
        self.inbound, self.outbound = build_transports(config)
        self.negotiation = NegotiationEngine(config, self.state, self.outbound, self.policy)

    async def run(self) -> None:
        ensure_agent_keys(self.config)
        log.info("agent.start", email=self.config.email)
        await self.state.initialize()

        async def handle_message(raw: bytes, meta: dict) -> None:
            await self.negotiation.handle_incoming(raw, meta)

        await asyncio.gather(
            self.inbound.watch(handle_message),
        )

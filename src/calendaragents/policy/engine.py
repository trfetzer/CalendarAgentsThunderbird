"""Policy enforcement for negotiation and commit steps."""

from __future__ import annotations

from dataclasses import dataclass

from ..config import PolicyDefaults


@dataclass
class PolicyDecision:
    allow_negotiate: bool
    require_commit_ui: bool


class PolicyEngine:
    def __init__(self, defaults: PolicyDefaults) -> None:
        self.defaults = defaults

    def evaluate_sender(self, sender: str, external: bool = True) -> PolicyDecision:
        allow_neg = self.defaults.auto_negotiate and (
            self.defaults.unknown_sender_autonomy or not external
        )
        require_commit_ui = (external and self.defaults.external_commit_requires_ui) or (
            not self.defaults.auto_commit
        )
        return PolicyDecision(allow_negotiate=allow_neg, require_commit_ui=require_commit_ui)

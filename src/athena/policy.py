"""Autonomy levels. Enforced in code at the point of execution, never by prompt alone."""

from __future__ import annotations

from enum import IntEnum
from typing import Protocol

from .config import Config


class Approver(Protocol):
    max_level: int


# Roles that never approve, whatever their level says (PRD R15): Operators run the install, Engineers fix defects,
# Viewers read dashboards.
NOT_REVIEWERS = frozenset({"operator", "engineer", "viewer"})


class Level(IntEnum):
    READ = 0  # read, classify, summarize
    DIAGNOSE = 1  # read-only diagnostics, internal notes and drafts
    TEMPLATED = 2  # approved templates, internal tasks, team notifications
    CUSTOMER = 3  # individualized customer or community replies
    PRIVILEGED = 4  # restarts, production config changes, repair actions
    RESTRICTED = 5  # data deletion, credential rotation, destructive restores


LEVEL_NAMES = {lvl: f"L{lvl.value}" for lvl in Level}


class Policy:
    def __init__(self, config: Config):
        self.config = config

    def needs_human(self, level: int) -> bool:
        return level >= self.config.policy.human_approval_from or level > self.config.policy.auto_allowed_up_to

    def approvals_required(self, level: int) -> int:
        """Restricted actions need two independent reviewers."""
        return 2 if level >= Level.RESTRICTED else 1

    def can_approve(self, reviewer: Approver | None, level: int) -> bool:
        if reviewer is None or getattr(reviewer, "role", None) in NOT_REVIEWERS:
            return False
        return reviewer.max_level >= level

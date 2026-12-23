"""Autonomy levels. Enforced in code at the point of execution, never by prompt alone."""

from __future__ import annotations

from enum import IntEnum
from typing import Protocol

from . import permissions
from .config import Config


class Approver(Protocol):
    max_level: int


# Roles that never approve, whatever their level says (PRD R15): by default Viewers, who see everything and change
# nothing. A live view of Settings → Roles & permissions ("Approves customer replies", round 9).
NOT_REVIEWERS = permissions.RolesWith("approve", holding=False)


class Level(IntEnum):
    READ = 0  # read, classify, summarize
    DIAGNOSE = 1  # read-only diagnostics, internal notes and drafts
    TEMPLATED = 2  # approved templates, internal tasks, team notifications
    CUSTOMER = 3  # individualized customer or community replies
    PRIVILEGED = 4  # restarts, production config changes, repair actions
    RESTRICTED = 5  # data deletion, credential rotation, destructive restores: Athena pages a person, who approves


LEVEL_NAMES = {lvl: f"L{lvl.value}" for lvl in Level}


class Policy:
    def __init__(self, config: Config):
        self.config = config

    def needs_human(self, level: int) -> bool:
        return level >= self.config.policy.human_approval_from or level > self.config.policy.auto_allowed_up_to

    def floor(self, default: int) -> int:
        """The lowest level an action of this default level can have for one product (automation/levels.py)."""
        if default >= Level.PRIVILEGED:
            return default
        approval = self.config.policy.human_approval_from
        return approval if default >= approval else Level.READ

    def approvals_required(self, level: int) -> int:
        """Restricted (L5) actions need policy.restricted_reviewers people. Unset, that is 1 with the pager on (the
        person the page reached, connectors/pager.py) and 2 without it: an install that doesn't page keeps two
        independent reviewers. Everything else needs one."""
        if level < Level.RESTRICTED:
            return 1
        set_to = self.config.policy.restricted_reviewers
        if set_to is None:
            return 1 if self.config.feature("pager") else 2
        return max(1, int(set_to))

    def can_approve(self, reviewer: Approver | None, level: int, product_id: str | None = None) -> bool:
        """`product_id`: the product the action is about, whose per-product level (PRD R18) applies instead."""
        if not Policy.is_reviewer(reviewer):
            return False
        if product_id:
            from .scope import scope_for

            return scope_for(reviewer).level_for(product_id) >= level  # type: ignore[arg-type]
        return reviewer.max_level >= level

    @staticmethod
    def is_reviewer(person: Approver | None) -> bool:
        """Whether this person's role may decide on drafts at all (edit, approve, reject): "Approves customer replies"
        in Settings → Roles & permissions. Someone without a role (an athena.yaml reviewer before roles) may."""
        return person is not None and not permissions.lacks(person, "approve")

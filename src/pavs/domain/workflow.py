"""Workflow test scenarios: what is tried on temporary Work Items after a person approved it.

A scenario says what to do and what must happen. It holds no result: that comes from the server's answer.
"""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class ScenarioKind(str, Enum):
    BLOCKED_TRANSITION = "blocked_transition"   # no way from one status to another
    MISSING_FIELD = "missing_field"             # an action without a field it demands
    MISSING_LINK = "missing_link"               # an action without a link it demands
    WRONG_LINK_STATUS = "wrong_link_status"     # an action while a linked Work Item has a status that is not accepted
    ALLOWED = "allowed"                         # the transition with everything it demands
    PERMISSION = "permission"                   # an operation as a real test account


class LinkNeed(BaseModel):
    """A second temporary Work Item, linked to the tested one."""
    role: str
    back: bool = False                          # the link starts at the other Work Item
    other_type: str
    other_status: str = ""                      # empty: the status the server gives a new item

    def describe(self) -> str:
        return f"a '{self.other_type}' linked with '{self.role}'" + (" (from the other item)" if self.back else "") + (f" in status '{self.other_status}'" if self.other_status else "")


class Scenario(BaseModel):
    id: str                                     # made from its content, so two runs can be compared
    kind: ScenarioKind
    title: str
    expected: str
    wi_type: str = ""
    from_status: str = ""
    to_status: str = ""
    action: str = ""
    try_actions: list[str] = Field(default_factory=list)       # blocked transition: actions that lead to the status from elsewhere
    field: str = ""                             # missing field
    required_fields: list[str] = Field(default_factory=list)   # filled together with the action
    prefill: list[str] = Field(default_factory=list)           # filled before the action, because a condition looks at the stored item
    links: list[LinkNeed] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)        # on the action, and not prepared by this program
    side_effects: list[str] = Field(default_factory=list)      # scripts and functions the server runs with the action
    case_ids: list[str] = Field(default_factory=list)          # checks this belongs to
    decides: list[str] = Field(default_factory=list)           # checks whose result it is; the others get a result line of their own
    requirements: list[str] = Field(default_factory=list)      # labels, for display
    why_not: str = ""                           # why it cannot be tried here

    @property
    def negative(self) -> bool:
        return self.kind not in (ScenarioKind.ALLOWED, ScenarioKind.PERMISSION)

    @property
    def items(self) -> int:
        """Temporary Work Items it creates at most."""
        return 0 if self.why_not else 1 + len(self.links)

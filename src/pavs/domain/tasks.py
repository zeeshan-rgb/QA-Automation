"""What an agent may do, who is acting right now, and the record of every attempt of a task."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from .errors import PavsError
from .models import utcnow


class Permission(str, Enum):
    READ_CONFIG = "read the project configuration"
    READ_API = "read through the API"
    ASK_MODEL = "send text to an AI model"
    BROWSER = "look at pages in the browser, after a person signed in"
    READ_LOGS = "read server logs"
    TEST_DATA = "create and delete temporary test items, after approval"


class PermissionRefused(PavsError):
    """An agent tried something it is not allowed to do."""


@dataclass(frozen=True)
class Actor:
    """The agent that is working in this thread, with the permissions of its current task."""
    agent: str
    may: frozenset[Permission]


_actor: ContextVar[Actor | None] = ContextVar("pavs_actor", default=None)


def acting() -> Actor | None:
    """None: no agent is at work here, a person started this. The person's application role is checked by the services."""
    return _actor.get()


@contextmanager
def act_as(actor: Actor):
    token = _actor.set(actor)
    try:
        yield actor
    finally:
        _actor.reset(token)


def refusal(*any_of: Permission) -> str | None:
    """Why the acting agent may not do this, or None. One of the named permissions is enough."""
    a = acting()
    if a is None or a.may.intersection(any_of):
        return None
    return f"The agent '{a.agent}' may not {' or '.join(p.value for p in any_of)} in this task."


def require(*any_of: Permission) -> None:
    why = refusal(*any_of)
    if why:
        raise PermissionRefused(why)


class TaskAttempt(BaseModel):
    """One attempt of one task, as it really ran. Kept when the task is repeated."""
    id: int = 0
    run_id: str
    key: str
    agent: str
    attempt: int = 1
    needs: list[str] = Field(default_factory=list)
    writes: bool = False
    status: str = "running"             # running | done | failed | stopped | timed_out | interrupted
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    detail: str = ""


# ---------------------------------------------------------------- what agents tell each other
class MessageType(str, Enum):
    TASK_ASSIGNED = "TASK_ASSIGNED"
    TASK_STARTED = "TASK_STARTED"
    TASK_COMPLETED = "TASK_COMPLETED"
    TASK_FAILED = "TASK_FAILED"
    TASK_REQUESTED = "TASK_REQUESTED"           # an agent asks the orchestrator for the work of another agent
    TASK_REFUSED = "TASK_REFUSED"               # the answer when that is not allowed
    FINDING_CREATED = "FINDING_CREATED"
    EVIDENCE_AVAILABLE = "EVIDENCE_AVAILABLE"
    REVIEW_REQUESTED = "REVIEW_REQUESTED"
    REVIEW_COMPLETED = "REVIEW_COMPLETED"
    CONFLICT_DETECTED = "CONFLICT_DETECTED"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    RETRY_REQUESTED = "RETRY_REQUESTED"


class AgentMessage(BaseModel):
    """One message of a run. `data` is for the receiving agent, `content` says the same for people. Never a verdict, never a secret."""
    id: int = 0
    run_id: str
    task: str = ""                      # key of the step it was sent from
    type: MessageType
    sender: str
    receiver: str
    content: str = ""
    priority: int = 0                   # higher first
    at: datetime = Field(default_factory=utcnow)
    status: str = "sent"                # sent | read | replaced (the task was repeated and said it again)
    evidence: list[str] = Field(default_factory=list)       # references, for example "test run 3f2a" or "check 91b0"
    data: dict[str, Any] = Field(default_factory=dict)


class ContextEntry(BaseModel):
    """One version of something the agents of a run share. The value itself is a part of the run; here is who made which version."""
    run_id: str
    key: str
    version: int = 1
    scope: str = "run"                  # project | run | agent (the working memory of one agent)
    task: str = ""
    agent: str = ""
    digest: str = ""
    at: datetime = Field(default_factory=utcnow)

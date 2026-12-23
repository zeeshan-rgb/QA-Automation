"""The tasks of a run and what depends on what. Pure logic: it starts nothing and knows no server."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ...domain.agents import StepStatus
from ...domain.errors import PavsError
from ...domain.tasks import Permission
from .catalog import by_name

FINISHED = (StepStatus.DONE, StepStatus.SKIPPED)


class GraphError(PavsError):
    """The tasks cannot be put in an order, or an agent would get more than it is allowed."""


@dataclass(frozen=True)
class Offer:
    """Work an agent may ask the orchestrator for, done by another agent. `make(key, input, needs)` gives the task."""
    agent: str
    title: str
    make: Callable[[str, dict, tuple[str, ...]], "Task"]


@dataclass(frozen=True)
class Task:
    """`work(t)` does it, `skip()` says why it is not needed (or None); both are only called when it is this task's turn."""
    key: str
    agent: str
    work: Callable[[Any], None]
    needs: tuple[str, ...] = ()
    after: tuple[str, ...] = ()                 # waits for these too, but also runs when they failed
    reads: tuple[str, ...] = ()                 # the parts of the shared context it uses; a newer version makes its result outdated
    gives: tuple[str, ...] = ()                 # the parts of the run it may change; anything else is a program error
    may: frozenset[Permission] = frozenset()    # never more than the catalog gives to the agent
    uses: tuple = ()                            # services.resources.Use
    priority: int = 0                           # higher first, among tasks that could start now
    skip: Callable[[], str | None] = field(default=lambda: None)

    @property
    def may_write(self) -> bool:
        return Permission.TEST_DATA in self.may


def check(tasks: list[Task]) -> list[Task]:
    """The tasks in an order in which each one comes after what it needs. Raises GraphError instead of running something wrong."""
    known = {t.key: t for t in tasks}
    if len(known) != len(tasks):
        raise GraphError("Two tasks have the same name.")
    for t in tasks:
        for n in (*t.needs, *t.after):
            if n not in known:
                raise GraphError(f"The task '{t.key}' needs '{n}', which does not exist.")
        agent = by_name(t.agent)
        extra = t.may - (agent.may if agent else frozenset())
        if extra:
            raise GraphError(f"The task '{t.key}' would let the agent '{t.agent}' {', '.join(sorted(p.value for p in extra))}. It is not allowed to.")
    out: list[Task] = []
    left = list(tasks)
    while left:
        have = {t.key for t in out}
        now = [t for t in left if have.issuperset((*t.needs, *t.after))]
        if not now:
            raise GraphError(f"These tasks wait for each other: {', '.join(sorted(t.key for t in left))}.")
        out += now
        left = [t for t in left if t not in now]
    return out


def ready(tasks: list[Task], status: dict[str, StepStatus]) -> list[Task]:
    """What could start now: not started, everything it needs is finished, and nothing it waits for can still come."""
    over = blocked_by(tasks, status)
    could = [t for t in tasks if status[t.key] == StepStatus.PENDING and all(status[n] in FINISHED for n in t.needs)
             and all(status[n] in (*FINISHED, StepStatus.FAILED) or n in over for n in t.after)]
    return sorted(could, key=lambda t: -t.priority)         # stable: otherwise in the order of the graph


def followers(needs: dict[str, list[str]], key: str) -> set[str]:
    """Everything that comes after this step, through any number of steps. `needs`: {step: the steps before it}."""
    out: set[str] = set()
    while True:
        more = {k for k, before in needs.items() if k not in out and (key in before or out.intersection(before))}
        if not more:
            return out
        out |= more


def blocked_by(tasks: list[Task], status: dict[str, StepStatus]) -> dict[str, str]:
    """{task that cannot run: the failed task behind it}, through any number of steps."""
    out: dict[str, str] = {}
    for t in tasks:                                         # in order, so what it needs has been looked at before
        for n in t.needs:
            cause = n if status[n] == StepStatus.FAILED else out.get(n)
            if cause and status[t.key] in (StepStatus.PENDING, StepStatus.BLOCKED):
                out[t.key] = cause
                break
    return out

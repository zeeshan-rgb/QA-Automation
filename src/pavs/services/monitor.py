"""What the control center shows about a run: agents, task graph, timeline and history.

Everything is put together from what was stored while the run worked. Nothing is estimated: progress is the number of finished steps,
a duration comes from the stored start and end of the attempts, and a step counts as working only while its run really is.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..domain.agents import AgentRun, EventKind, LlmCall, RunEvent, RunStep, StepStatus
from ..domain.models import utcnow
from ..domain.tasks import AgentMessage, ContextEntry, MessageType as M, TaskAttempt
from ..domain.testing import TestRunRecord
from ..engines.agents.catalog import AGENTS, ORCHESTRATOR, REPORTING, REVIEWER, by_name
from ..engines.agents.graph import followers
from .exchange import CONTEXT

APPROVAL = "approval"                   # the box between the plan and the checks: a person, not a task
YOU = "You"
BEFORE_APPROVAL = ("inspect", "scripts", "rules", "analyst", "configuration", "workflow", "strategy", "review-plan")
# the states a step, an agent or the approval can have, and how they are called
STATE = {"running": "working", "failed": "failed", "interrupted": "interrupted", "blocked": "not started", "you": "waiting for you", "pending": "waiting", "done": "finished", "skipped": "not needed",
         "unused": "not in this run"}
RUN_STATE = {"analysing": "running", "executing": "running", "awaiting_approval": "you", "completed": "done", "failed": "failed", "interrupted": "interrupted"}
ATTEMPT_TEXT = {"done": "finished", "failed": "failed", "stopped": "stopped", "timed_out": "took too long", "interrupted": "cut off", "running": "working"}


@dataclass(frozen=True)
class AgentLine:
    """One agent, as it stands in this run."""
    agent: str
    role: str
    state: str                          # a key of STATE
    task: str
    finished: int
    total: int
    seconds: float | None               # None: it has not worked in this run
    model: str                          # '' without AI
    last_at: datetime | None = None
    last: str = ""


@dataclass(frozen=True)
class Node:
    """A step in the task graph. `needs` holds only direct lines: what is reached through another step is left out."""
    key: str
    title: str
    agent: str
    state: str
    detail: str
    needs: tuple[str, ...]
    level: int
    after_approval: bool
    seconds: float | None = None
    attempts: int = 0


@dataclass(frozen=True)
class Bar:
    """One attempt. `end` is now while it is working."""
    key: str
    agent: str
    title: str
    status: str
    start: datetime
    end: datetime
    detail: str = ""


@dataclass(frozen=True)
class Moment:
    at: datetime
    phase: str
    who: str
    what: str
    beside: str = ""                    # other agents that were working at that moment
    bad: bool = False


@dataclass
class Watch:
    """The stored records of one run, and what follows from them."""
    run: AgentRun
    state: str                          # AgentService.state: 'interrupted' when nobody is working on it any more
    needs: dict[str, tuple[str, ...]]   # step -> the steps before it, as the orchestrator uses them
    attempts: list[TaskAttempt]
    messages: list[AgentMessage]
    events: list[RunEvent]
    calls: list[LlmCall]
    context: list[ContextEntry]
    models: dict[str, str]              # agent -> provider and model in this run
    record: TestRunRecord | None = None
    now: datetime = field(default_factory=utcnow)

    def __post_init__(self) -> None:
        self.alive = self.state in ("analysing", "executing")
        if not self.attempts:                       # a run of the first versions kept only the last attempt, in the step itself
            self.attempts = [TaskAttempt(run_id=self.run.id, key=s.key, agent=s.agent, attempt=max(s.attempts, 1), started_at=s.started_at, finished_at=s.finished_at, detail=s.detail,
                                         status="done" if s.status == StepStatus.DONE else "failed" if s.status == StepStatus.FAILED else "running") for s in self.run.steps if s.started_at]

    # ------------------------------------------------------------------ states and times
    def step_state(self, s: RunStep) -> str:
        return "interrupted" if s.status == StepStatus.RUNNING and not self.alive else s.status.value

    def _status(self, a: TaskAttempt) -> str:
        return "interrupted" if a.status == "running" and not self.alive else a.status

    def bars(self) -> list[Bar]:
        """Every attempt with a known end. When the application was closed in the middle, nobody knows how long it still worked."""
        titles = {s.key: s.title for s in self.run.steps}
        return [Bar(a.key, a.agent, titles.get(a.key, a.key), self._status(a), a.started_at, a.finished_at or (self.now if self._status(a) == "running" else a.started_at), a.detail) for a in self.attempts]

    def together(self) -> tuple[int, float, float]:
        """(most tasks at the same moment, seconds with two or more, seconds with at least one)"""
        edges = sorted([(b.start, 1) for b in self.bars() if b.end > b.start] + [(b.end, -1) for b in self.bars() if b.end > b.start], key=lambda x: (x[0], x[1]))
        n = most = 0
        busy = both = 0.0
        for (at, d), (then, _d) in zip(edges, edges[1:] + edges[-1:]):
            n += d
            most = max(most, n)
            span = (then - at).total_seconds()
            busy += span if n >= 1 else 0
            both += span if n >= 2 else 0
        return most, both, busy

    # ------------------------------------------------------------------ the agents
    def agents(self) -> list[AgentLine]:
        used = {s.agent for s in self.run.steps}
        names = [a.name for a in AGENTS] + sorted(used - {a.name for a in AGENTS})
        return [self._line(n) for n in names]

    def _line(self, name: str) -> AgentLine:
        steps = [s for s in self.run.steps if s.agent == name]
        last = self._last(name)
        role = by_name(name).purpose if by_name(name) else ""
        spent = [b.end - b.start for b in self.bars() if b.agent == name]
        seconds = sum(d.total_seconds() for d in spent) if spent else None
        model = self.models.get(name, "")
        if name == ORCHESTRATOR:
            left = [s for s in self.run.steps if s.status not in (StepStatus.DONE, StepStatus.SKIPPED)]
            return AgentLine(name, role, RUN_STATE.get(self.state, "pending"), self._doing(), len(self.run.steps) - len(left), len(self.run.steps), self.together()[2] if self.attempts else None, model, *last)
        if name == REPORTING:
            n = sum(e.agent == name for e in self.events)
            return AgentLine(name, role, "done" if n else "pending", f"{n} report(s) written" if n else "on request, when there are results", n, n, None, model, *last)
        if not steps:
            return AgentLine(name, role, "unused", "", 0, 0, None, model, *last)
        states = [self.step_state(s) for s in steps]
        state = next((x for x in ("running", "failed", "interrupted", "blocked", "pending", "done", "skipped") if x in states))
        now = [s for s, x in zip(steps, states) if x == state]
        return AgentLine(name, role, state, "; ".join(s.title for s in (now[-1:] if state in ("done", "skipped") else now[:1] if state == "pending" else now)),
                         sum(x in ("done", "skipped") for x in states), len(steps), seconds, model, *last)

    def _doing(self) -> str:
        working = [s.agent for s in self.run.steps if self.step_state(s) == "running"]
        if working:
            return f"{len(working)} task(s) at work: {', '.join(working)}"
        return {"awaiting_approval": "The plan waits for your approval", "approved": "Approved, not started", "paused": "Paused by you", "completed": "All tasks are finished", "cancelled": "Stopped by you",
                "rejected": "You rejected the plan", "interrupted": "The application was closed while it worked", "failed": self.run.error}.get(self.state, "Not started" if self.state == "created" else "Choosing the next task")

    def _last(self, name: str) -> tuple[datetime | None, str]:
        said = [(m.at, m.content) for m in self.messages if m.sender == name] + [(e.at, e.message) for e in self.events if e.agent == name]
        return max(said, key=lambda x: x[0], default=(None, ""))

    # ------------------------------------------------------------------ the graph
    def graph(self) -> list[Node]:
        """The steps with what each one waits for, and the approval between the two halves of the run."""
        steps = {s.key: s for s in self.run.steps}
        second = {k for k, s in steps.items() if self._after(s, steps)}
        needs = {k: [n for n in self.needs.get(k, ()) if n in steps] for k in steps}
        first_ones, waited_for = [k for k in steps if k in second and not needs[k]], {n for k, x in needs.items() if k not in second for n in x}
        needs[APPROVAL] = [k for k in steps if k not in second and k not in waited_for]
        for k in first_ones:
            needs[k] = [APPROVAL]
        direct = {k: tuple(n for n in x if not any(n in _before(needs, o) for o in x if o != n)) for k, x in needs.items()}
        level: dict[str, int] = {}

        def depth(k: str) -> int:
            if k not in level:
                level[k] = 0
                level[k] = max((depth(n) + 1 for n in needs[k] if n != APPROVAL), default=0)
            return level[k]
        out = []
        for k, s in steps.items():
            spent = [b.end - b.start for b in self.bars() if b.key == k]
            out.append(Node(k, s.title, s.agent, self.step_state(s), s.detail, direct[k], depth(k), k in second, sum(d.total_seconds() for d in spent) if spent else None, s.attempts))
        state = "failed" if self.state == "rejected" else "done" if self.run.approvals and self.state != "awaiting_approval" else "you" if self.state == "awaiting_approval" else "pending"
        words = {"failed": "rejected by you", "done": f"approved by {self.run.approvals[-1].by}" if self.run.approvals else "", "you": "nothing runs until you decide"}.get(state, "")
        at = next((i for i, n in enumerate(out) if n.after_approval), len(out))
        out.insert(at, Node(APPROVAL, "Your approval", YOU, state, words, direct[APPROVAL], depth(APPROVAL), False))
        return out

    @staticmethod
    def _after(s: RunStep, steps: dict[str, RunStep]) -> bool:
        while s.asked_by and s.asked_by in steps:
            s = steps[s.asked_by]
        return s.key not in BEFORE_APPROVAL

    # ------------------------------------------------------------------ the history
    def history(self) -> list[Moment]:
        """Planning, assignment, parallel work, communication, review, approval and reporting, in the order in which they happened."""
        steps = {s.key: s for s in self.run.steps}
        bars = self.bars()

        def beside(at: datetime, own: str) -> str:
            return ", ".join(dict.fromkeys(b.agent for b in bars if b.start <= at < b.end and b.key != own))

        def part(key: str) -> str:
            s = steps.get(key)
            return "Review" if s is not None and s.agent == REVIEWER else "Checks" if s is not None and self._after(s, steps) else "Planning"
        out = []
        for m in self.messages:
            if m.type in (M.TASK_STARTED, M.TASK_FAILED, M.TASK_COMPLETED):
                continue                                                    # the attempts below say the same with their real times
            phase = "Assignment" if m.type in (M.TASK_ASSIGNED, M.TASK_REQUESTED, M.TASK_REFUSED, M.RETRY_REQUESTED) else "Approval" if m.type == M.APPROVAL_REQUIRED else \
                "Review" if m.type in (M.REVIEW_REQUESTED, M.REVIEW_COMPLETED) else "Communication"
            out.append(Moment(m.at, phase, f"{m.sender} to {m.receiver}", m.content, beside(m.at, m.task), m.type in (M.TASK_REFUSED, M.CONFLICT_DETECTED)))
        for b in bars:
            out.append(Moment(b.start, part(b.key), b.agent, f"Started: {b.title}", beside(b.start, b.key)))
            if b.status != "running":
                out.append(Moment(b.end, part(b.key), b.agent, f"{ATTEMPT_TEXT[b.status].capitalize()}: {b.title}" + (f" ({b.detail})" if b.detail else ""), beside(b.end, b.key), b.status != "done"))
        for e in self.events:
            if e.kind == EventKind.PERSON and not e.data.get("chat"):
                out.append(Moment(e.at, "Approval" if e.data.get("decision") or " approved the plan. " in e.message else "Control", YOU, e.message))
            elif e.agent == REPORTING:
                out.append(Moment(e.at, "Reporting", e.agent, e.message))
            elif e.kind == EventKind.SYSTEM and e.message.startswith("Skipped: "):
                out.append(Moment(e.at, "Assignment", ORCHESTRATOR, e.message))
        return sorted(out, key=lambda x: x.at)

    # ------------------------------------------------------------------ one agent
    def about(self, name: str) -> list[tuple[str, list[str]]]:
        """Objective, work, input, output, tools, evidence, attempts and activity of one agent. Empty parts are left out."""
        info, steps = by_name(name), [s for s in self.run.steps if s.agent == name]
        keys = {s.key for s in steps}
        made = {(c.key, c.version): c for c in self.context}
        titles = {s.key: s.title for s in self.run.steps}

        def reads(s: RunStep) -> list[str]:
            out = []
            for k, v in s.read.items():
                who = made.get((k, v))
                out.append(f"{CONTEXT[k][0] if k in CONTEXT else k}" + (f", version {v}, from {who.agent}" if who else f", version {v}" if v else ", which did not exist yet")
                           + (" (there is a newer version now)" if k in CONTEXT and CONTEXT[k][0] in s.outdated else ""))
            return out + [f"asked for: {k} = {_short(v)}" for k, v in s.input.items()]
        one = len(steps) == 1
        got = [m for m in self.messages if m.receiver == name and m.sender != ORCHESTRATOR and m.type not in (M.TASK_STARTED, M.TASK_COMPLETED, M.TASK_FAILED)]
        sent = [m for m in self.messages if m.sender == name and m.receiver != ORCHESTRATOR and m.status != "replaced"]
        tries = [a for a in self.attempts if a.agent == name]
        span = lambda a: f"{(a.finished_at - a.started_at).total_seconds():.1f} s" if a.finished_at else ""  # noqa: E731
        parts = [
            ("Objective", [info.purpose + (f" ({info.note})" if info.note else "")] if info else []),
            ("Assigned work", [f"{s.title}: {STATE[self.step_state(s)]}" + (f". {s.detail}" if s.detail else "") + (f". Asked for by '{titles.get(s.asked_by, s.asked_by)}'" if s.asked_by else "") for s in steps]
             or ([self._doing()] if name == ORCHESTRATOR else [])),
            ("Input", [("" if one else f"{s.title}: ") + x for s in steps for x in reads(s)] + [f"message from {m.sender}: {m.content}" for m in got]),
            ("Output", [f"{CONTEXT[c.key][0] if c.key in CONTEXT else c.key}, version {c.version}" for c in self.context if c.task in keys] + [f"message to {m.receiver}: {m.content}" for m in sent]),
            ("Tools used", self._tools(name, keys)),
            ("Is allowed to", sorted(p.value for p in info.may) or ["work with what is already in the run"] if info and name != ORCHESTRATOR else ["give work to the agents, one or several at once; it does no test itself"]),
            ("Evidence", self._proof(name, sent)),
            ("Attempts and errors", [f"{a.started_at.astimezone():%H:%M:%S} {titles.get(a.key, a.key)}, attempt {a.attempt}: {ATTEMPT_TEXT[self._status(a)]}"
                                     + (f" after {span(a)}" if span(a) else "") + (f". {a.detail}" if a.detail and a.status != "done" else "") for a in tries]),
            ("Activity", [f"{e.at.astimezone():%H:%M:%S} {e.message}" for e in self.events if e.agent == name])]
        return [(t, x) for t, x in parts if x]

    def _tools(self, name: str, keys: set[str]) -> list[str]:
        """What was really used, taken from what was recorded about it."""
        run, rec, out = self.run, self.record, []
        used: dict[str, list[LlmCall]] = {}
        for c in self.calls:
            if c.agent == name:
                used.setdefault(f"{c.provider}: {c.model}", []).append(c)
        out += [f"AI model {k}: {len(x)} request(s), {sum(c.input_tokens for c in x):,} tokens in, {sum(c.output_tokens for c in x):,} out" for k, x in used.items()]
        if "inspect" in keys and run.discovery:
            out += [f"Polarion {k}: {v}" for k, v in run.discovery.providers.items()]
        if "scripts" in keys and run.scripts:
            out.append(f"files of {run.scripts.source}")
        if "browser" in keys and run.ui:
            out.append(f"{run.ui.browser}, signed in as {run.ui.user or 'an unknown user'}: {len(run.ui.pages)} page(s)")
        if "execute" in keys and rec:
            out += [f"{e.provider} {e.method} {e.endpoint} ({e.count}x, answer {e.status or 'none'})" for e in rec.endpoints]
        if "evidence" in keys and run.evidence and run.evidence.log.files:
            out.append(f"server log: {', '.join(run.evidence.log.files)}")
        return out

    def _proof(self, name: str, sent: list[AgentMessage]) -> list[str]:
        told = [m for m in self.messages if m.sender == name and m.evidence and m.status != "replaced"]
        out = list(dict.fromkeys(x for m in told for x in m.evidence))
        if any(s.key == "browser" and s.agent == name for s in self.run.steps) and self.run.ui:
            out += [f"screenshot: {s.caption}" for p in self.run.ui.pages for s in p.shots]
        return out


def _before(needs: dict[str, list[str]], key: str) -> set[str]:
    return {k for k in needs if key in followers(needs, k)}


def _short(v) -> str:
    text = f"{len(v)} check(s)" if isinstance(v, list) else str(v)
    return text if len(text) <= 120 else text[:120] + "..."


class Axis:
    """Puts real times on a line from 0 to 1. Long pauses, for example until a person approves, are drawn short and named."""
    PAUSE = 0.05                        # how much of the line a pause gets

    def __init__(self, bars: list[Bar], longest: float = 2.0) -> None:
        spans: list[list[datetime]] = []
        for b in sorted(bars, key=lambda b: b.start):
            if spans and (b.start - spans[-1][1]).total_seconds() <= longest:
                spans[-1][1] = max(spans[-1][1], b.end)
            else:
                spans.append([b.start, b.end])
        busy = sum(max((b - a).total_seconds(), 0.001) for a, b in spans)
        room = 1 - self.PAUSE * max(len(spans) - 1, 0) if len(spans) < 1 / self.PAUSE / 2 else 0.5
        gap = (1 - room) / max(len(spans) - 1, 1)
        self.parts: list[tuple[datetime, datetime, float, float]] = []       # from, to, and where on the line
        self.pauses: list[tuple[float, float, float]] = []                    # where, where to, seconds
        x = 0.0
        for i, (a, b) in enumerate(spans):
            if i:
                self.pauses.append((x, x + gap, (a - spans[i - 1][1]).total_seconds()))
                x += gap
            w = room * max((b - a).total_seconds(), 0.001) / busy
            self.parts.append((a, b, x, x + w))
            x += w

    def at(self, t: datetime) -> float:
        before = 0.0
        for a, b, x0, x1 in self.parts:
            if t < a:
                return (before + x0) / 2                    # inside a pause
            if t <= b:
                return x0 + (x1 - x0) * ((t - a).total_seconds() / max((b - a).total_seconds(), 0.001))
            before = x1
        return before


def seconds_text(s: float | None) -> str:
    if s is None:
        return "-"
    return "under 0.1 s" if s < 0.1 else f"{s:.1f} s" if s < 60 else f"{int(s // 60)} min {int(s % 60)} s" if s < 3600 else f"{int(s // 3600)} h {int(s % 3600 // 60)} min"

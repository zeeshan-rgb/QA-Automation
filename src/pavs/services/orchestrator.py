"""Runs the tasks of a run: several at once where nothing speaks against it, each with only the permissions it needs.

- Tasks work in threads, because every service here is blocking and tested that way.
- Only this module changes the run. A task works on its own copy and hands over the parts it is allowed to change.
- A failed task stops only what depends on it. Repeating is automatic only for reading tasks and temporary problems.
- A task that may write is never repeated, never given up on: it is asked to stop and has the time to clean up.
- Nothing is estimated: a step is 'running' when its thread is, and every attempt is stored with its real start and end.
"""
from __future__ import annotations

import queue
import threading
import time
import json
from dataclasses import dataclass, field, replace
from typing import Callable

from ..domain.agents import AgentRun, EventKind, RunStep, StepStatus
from ..domain.errors import ConfigurationError, PavsError, PolarionApiError, TransportError
from ..domain.models import utcnow
from ..domain.tasks import Actor, AgentMessage, MessageType, Permission, TaskAttempt, act_as
from ..engines.agents.catalog import ORCHESTRATOR, by_name
from ..engines.agents.graph import FINISHED, GraphError, Offer, Task, blocked_by, check, followers, ready
from ..infra.logging_setup import get_logger
from ..infra.redaction import scrub
from ..infra.storage import AgentRepository
from ..llm.base import LlmCancelled, LlmError
from .connections import ConnectionService
from .exchange import CONTEXT, Exchange, RunView
from .resources import Resources

log = get_logger("orchestrator")
DEFAULT_PARALLEL, MAX_PARALLEL = 3, 6
RETRY_WAIT = (5.0, 20.0)
MAX_REQUESTS, MAX_DEPTH = 20, 3         # tasks that agents may ask for, per run, and how long such a chain may be
MAX_REPEATS = 5                         # attempts after which an outdated result is only marked
NEEDS_APPROVAL = frozenset({Permission.TEST_DATA, Permission.BROWSER, Permission.READ_LOGS})      # a person approved these for the planned steps only
YOU = "You"
POLL = 0.2                              # only while a task waits for something another run is using


class RunCancelled(PavsError):
    """The user stopped the run. It can be resumed."""


class TaskTimeout(PavsError):
    """A reading task took longer than its limit."""


class StillFailed(PavsError):
    """The repeated task worked, and another one that failed before was left as it is."""


class Control:
    """Stop and pause for one run. Stopping also reaches the tasks that are working."""

    def __init__(self) -> None:
        self.stop, self.pause = threading.Event(), threading.Event()
        self._children: list[threading.Event] = []
        self._lock = threading.Lock()

    def child(self) -> threading.Event:
        with self._lock:
            ev = threading.Event()
            if self.stop.is_set():
                ev.set()
            self._children.append(ev)
            return ev

    def cancel(self) -> None:
        with self._lock:
            self.stop.set()
            for ev in self._children:
                ev.set()


@dataclass(eq=False)
class Working:
    """What one task gets: its own copy of the run and of its step, and the ways to say something."""
    task: Task
    run: AgentRun
    step: RunStep
    cancel: threading.Event
    report: Callable[[str, int], None]
    keep: Callable[[], None] = lambda: None     # store what there is so far, also when the task fails later
    deadline: float | None = None
    given_up: bool = False                      # over its limit: whatever still comes from it is thrown away
    before: dict = field(default_factory=dict)
    changed: set = field(default_factory=set)
    refs: list[str] = field(default_factory=list)       # evidence named in the message that it is finished
    exchange: Exchange | None = None
    request: Callable[[str, str, dict], bool] | None = None

    def _here(self) -> None:
        if self.given_up:
            raise RunCancelled("Stopped.")

    def tell(self, receiver: str, type: MessageType, content: str, data: dict | None = None, evidence=(), priority: int = 0) -> None:
        """A message to another agent. It is read when that agent's task runs."""
        self._here()
        self.exchange.send(type, self.task.agent, receiver, content, self.task.key, evidence, data, priority)

    def inbox(self) -> list[AgentMessage]:
        return self.exchange.inbox(self.task.agent)

    def publish(self, key: str, value: str) -> None:
        """A new version of something shared that is not itself a part of the run."""
        self._here()
        self.exchange.put(key, value, self.task.key, self.task.agent)

    def ask(self, offer: str, why: str, **input) -> bool:
        """Ask the orchestrator for the work of another agent, after this task. False: not possible, the reason is in the messages."""
        self._here()
        return self.request(offer, why, input)


class Orchestrator:
    def __init__(self, repo: AgentRepository, connections: ConnectionService, resources: Resources, event: Callable[..., None]) -> None:
        self.repo, self.connections, self.resources, self.event = repo, connections, resources, event
        self.retry_wait = RETRY_WAIT
        self.limit_s: dict[str, float] = {}     # step key -> seconds, instead of the limit in the catalog

    @property
    def parallel(self) -> int:
        return min(max(self.repo.parallel() or DEFAULT_PARALLEL, 1), MAX_PARALLEL)

    # ------------------------------------------------------------------ the loop
    def run(self, run: AgentRun, tasks: list[Task], control: Control, progress=None, offers: dict[str, Offer] | None = None, only: str = "") -> bool:
        """Blocking. True: everything is finished; False: paused. Raises RunCancelled, or the problem of the first task that failed.

        `only`: of the tasks that failed before, just this one is tried again, with everything that waits for it."""
        offers = offers or {}
        asked = {s.key: s.asked_by for s in run.steps if s.offer}
        for s in run.steps:                         # asked for before an interruption
            if s.offer in offers:
                tasks = _with_child(tasks, offers[s.offer].make(s.key, s.input, (s.asked_by,)), asked)
        tasks = check(tasks)
        steps = {t.key: run.step(t.key) for t in tasks}
        exchange = Exchange(self.repo, run.id, lambda m: self.event(run, EventKind.SYSTEM, m, ORCHESTRATOR))
        for t in tasks:
            s = steps[t.key]
            if s.interrupted_write:
                raise ConfigurationError(f"'{s.title}' was interrupted and may have changed something in Polarion. It is not repeated automatically: "
                                         "check the project and clean up the test data, then start a new run.")
        for a in self.repo.attempts(run.id):
            if a.status == "running":               # the application was closed or crashed in the middle of it
                a.status = "interrupted"
                self.repo.end_attempt(a)
        lock, results, working = threading.RLock(), queue.Queue(), {}
        with lock:
            for t in tasks:
                steps[t.key].needs = [*t.needs, *t.after]
                if steps[t.key].status not in FINISHED and not (only and t.key != only and steps[t.key].status == StepStatus.FAILED):
                    steps[t.key].status = StepStatus.PENDING
            self._outdated(run, tasks, exchange)
            self.repo.save(run)

        def request(w: Working, offer: str, why: str, input: dict) -> bool:
            nonlocal tasks
            with lock:
                child, reason = self._child(run, w.task, offer, input, offers, asked)
                name = offers[offer].agent if offer in offers else ORCHESTRATOR
                exchange.send(MessageType.TASK_REQUESTED, w.task.agent, name, f"{offer}: {why}", w.task.key, data=input)
                if child is not None and run.step(child.key) is None:
                    try:
                        more = check(_with_child(tasks, child, asked | {child.key: w.task.key}))
                    except GraphError as exc:
                        child, reason = None, str(exc)
                if child is None:
                    exchange.send(MessageType.TASK_REFUSED, ORCHESTRATOR, w.task.agent, reason, w.task.key)
                    if offer in offers and by_name(name).may & NEEDS_APPROVAL:
                        exchange.send(MessageType.APPROVAL_REQUIRED, ORCHESTRATOR, YOU, f"{w.task.agent} asked for: {offers[offer].title}. {reason}", w.task.key)
                    self.event(run, EventKind.SYSTEM, f"Not started for {w.task.agent}: {offer}. {reason}", ORCHESTRATOR)
                    return False
                if run.step(child.key) is None:
                    asked[child.key] = w.task.key
                    run.steps.insert(run.steps.index(run.step(w.task.key)) + 1, RunStep(key=child.key, agent=child.agent, title=offers[offer].title, asked_by=w.task.key, offer=offer, input=input))
                    tasks = more
                    for t in tasks:
                        steps[t.key] = run.step(t.key)
                        steps[t.key].needs = [*t.needs, *t.after]
                elif steps[child.key].status in FINISHED:
                    steps[child.key].status = StepStatus.PENDING        # asked again by a repeated task
                self.repo.save(run)
            self.event(run, EventKind.SYSTEM, f"{w.task.agent} asked {child.agent}: {offers[offer].title}. {why}", ORCHESTRATOR)
            return True
        limit, first = self.parallel, None
        try:
            while True:
                waiting = False
                while len(working) < limit and not control.stop.is_set() and not control.pause.is_set():
                    with lock:
                        status = {k: s.status for k, s in steps.items()}
                        could = ready(tasks, status)
                    skipped = next(((t, why) for t in could if (why := t.skip())), None)
                    if skipped:
                        self._skip(run, *skipped, steps[skipped[0].key], lock)
                        continue
                    w = next((w for t in could if (w := self._prepare(run, t, steps[t.key], control, progress, lock, exchange, request)) is not None), None)
                    if w is None:
                        waiting = bool(could)
                        break
                    working[w.task.key] = w
                    threading.Thread(target=self._work, args=(w, results), name=f"agent-{w.task.key}", daemon=True).start()
                if not working and not waiting:
                    break
                try:
                    w, exc = results.get(timeout=self._patience(working.values(), waiting, control))
                    if w.given_up:
                        continue
                except queue.Empty:
                    w = next((x for x in working.values() if x.deadline is not None and time.monotonic() >= x.deadline), None)
                    if w is None:
                        continue
                    minutes = (self.limit_s.get(w.task.key) or by_name(w.task.agent).minutes * 60) / 60
                    with lock:
                        w.given_up = True
                    w.cancel.set()
                    exc = TaskTimeout(f"'{w.step.title}' took longer than {minutes:g} minute(s) and was stopped.")
                del working[w.task.key]
                exc = self._finish(run, w, exc, steps[w.task.key], lock)
                first = first or exc
                with lock:
                    if exc is None and self._outdated(run, tasks, exchange):
                        self.repo.save(run)
        except BaseException:                       # for example Ctrl+C: nothing that may write is left alone
            control.cancel()
            while any(w.task.may_write for w in working.values()):
                w, _exc = results.get()
                working.pop(w.task.key, None)
            raise
        if control.stop.is_set():
            raise RunCancelled("Stopped.")
        status = {k: s.status for k, s in steps.items()}
        with lock:
            for key, cause in blocked_by(tasks, status).items():
                steps[key].status, steps[key].detail = StepStatus.BLOCKED, f"not started, because '{steps[cause].title}' failed"
            self.repo.save(run)
        if first is not None:
            raise first
        rest = [s for s in steps.values() if s.status == StepStatus.FAILED]
        if rest and not control.pause.is_set():
            raise StillFailed(f"'{steps[only].title}' worked this time. Still failed: " + "; ".join(f"'{s.title}' ({s.detail})" for s in rest))
        return all(s.status in FINISHED for s in steps.values())

    @staticmethod
    def _patience(working, waiting: bool, control: Control) -> float | None:
        ends = [w.deadline for w in working if w.deadline is not None]
        until = max(0.0, min(ends) - time.monotonic()) if ends else None
        return min(POLL, until) if waiting and until is not None else POLL if waiting else until

    # ------------------------------------------------------------------ work that an agent asked for
    @staticmethod
    def _child(run: AgentRun, asking: Task, offer: str, input: dict, offers: dict[str, Offer], asked: dict[str, str]) -> tuple[Task | None, str]:
        """(the task, '') or (None, why not). What decides is the permission of the agent that would do the work, not of the one that asks."""
        info = by_name(asking.agent)
        if offer not in offers:
            return None, "Nobody offers this in this part of the run."
        if info is None or offer not in info.asks:
            return None, f"The agent '{asking.agent}' may not ask for this."
        o = offers[offer]
        same = lambda s: s.offer == offer and json.dumps(s.input, sort_keys=True) == json.dumps(input, sort_keys=True)  # noqa: E731
        before = next((s for s in run.steps if same(s)), None)
        if before is not None:
            return (o.make(before.key, before.input, (asking.key,)), "") if before.asked_by == asking.key else (None, f"The same was already asked for by '{run.step(before.asked_by).title}'.")
        depth, k = 1, asking.key
        while k in asked:
            depth, k = depth + 1, asked[k]
        if depth > MAX_DEPTH:
            return None, f"Agents may pass work on {MAX_DEPTH} times in a row, not more."
        if len(asked) >= MAX_REQUESTS:
            return None, f"The agents of this run have already asked for {MAX_REQUESTS} tasks."
        child = o.make(f"{offer}-{1 + sum(s.offer == offer for s in run.steps)}", input, (asking.key,))
        special = child.may & NEEDS_APPROVAL
        if special:
            return None, f"It would {' and '.join(sorted(p.value for p in special))}. You approved that for the planned steps only, so this needs a new run with your approval."
        return child, ""

    # ------------------------------------------------------------------ work based on an old version
    def _outdated(self, run: AgentRun, tasks: list[Task], exchange: Exchange) -> bool:
        """A finished step whose basis was changed by somebody before or beside it is done again; if it wrote, it is only marked."""
        known, needs, hit = {t.key: t for t in tasks}, {s.key: s.needs for s in run.steps}, False
        for s in run.steps:
            if s.status != StepStatus.DONE or not s.read:
                continue
            ignore = {s.key} | followers(needs, s.key)
            newer = [CONTEXT[k][0] for k, v in s.read.items() if exchange.newer(k, v, ignore)]
            if newer == s.outdated:
                continue
            t, hit = known.get(s.key), True
            what = f"the {' and the '.join(newer)} changed after it"
            if t is None or t.may_write or s.attempts >= MAX_REPEATS:
                s.outdated = newer
                self.event(run, EventKind.SYSTEM, f"Outdated: '{s.title}', because {what}. It is not repeated automatically.", ORCHESTRATOR)
                continue
            s.status, s.detail, s.outdated = StepStatus.PENDING, "", []
            exchange.send(MessageType.RETRY_REQUESTED, ORCHESTRATOR, s.agent, f"'{s.title}' again, because {what}.", s.key)
            self.event(run, EventKind.SYSTEM, f"'{s.title}' is done again, because {what}.", ORCHESTRATOR)
        return hit

    # ------------------------------------------------------------------ one task
    def _skip(self, run: AgentRun, task: Task, why: str, step: RunStep, lock) -> None:
        with lock:
            step.status, step.detail = StepStatus.SKIPPED, why
            self.repo.save(run)
        self.event(run, EventKind.SYSTEM, f"Skipped: {step.title} ({why})", step.agent)

    def _prepare(self, run: AgentRun, task: Task, step: RunStep, control: Control, progress, lock, exchange: Exchange, request) -> Working | None:
        """None: something it needs is in use by another task or another run."""
        cancel = control.child()

        def report(message: str, pct: int) -> None:
            if cancel.is_set():
                raise RunCancelled("Stopped.")
            if progress:
                progress(message, pct)
        w = Working(task, run, step, cancel, report)
        if not self.resources.take(w, task.uses):
            return None
        w.keep = lambda: self._keep(run, w, step, lock)
        try:
            with lock:
                step.status, step.started_at, step.finished_at, step.detail = StepStatus.RUNNING, utcnow(), None, ""
                step.attempts += 1
                step.outdated, step.read = [], {k: exchange.version(k) for k in task.reads}
                if step.attempts > 1:
                    exchange.starts_again(task.key)
                w.exchange, w.request = exchange, lambda *a: request(w, *a)
                w.run, w.step = RunView.of(run, {*task.reads, *task.gives}), step.model_copy()
                w.before = {f: getattr(run, f) for f in type(run).model_fields}
                self.repo.save(run)
                w.run.updated_at = run.updated_at
                w.before["updated_at"] = run.updated_at
        except BaseException:
            self.resources.give_back(w)
            raise
        info = by_name(task.agent)
        seconds = self.limit_s.get(task.key) or (info.minutes * 60 if info else None)
        w.deadline = time.monotonic() + seconds if seconds and not task.may_write else None
        exchange.send(MessageType.TASK_ASSIGNED, ORCHESTRATOR, task.agent, step.title, task.key, data={"reads": dict(step.read), "attempt": step.attempts})
        self.event(run, EventKind.TOOL, f"Started: {step.title}", step.agent)
        return w

    def _work(self, w: Working, results: queue.Queue) -> None:
        """In the thread of the task. Retries stay here, so a repeated task keeps its place and its resources."""
        exc: BaseException | None = None
        info = by_name(w.task.agent)
        tries = 1 + (0 if w.task.may_write or info is None else info.retries)
        try:
            with act_as(Actor(w.task.agent, w.task.may)), self.connections.use():
                w.exchange.send(MessageType.TASK_STARTED, w.task.agent, ORCHESTRATOR, w.step.title, w.task.key)
                for n in range(tries):
                    exc = self._attempt(w)
                    if exc is None or n == tries - 1 or w.cancel.is_set() or not temporary(exc):
                        break
                    wait = self.retry_wait[min(n, len(self.retry_wait) - 1)]
                    self.event(w.run, EventKind.SYSTEM, f"{scrub(str(exc))} This is a temporary problem: trying '{w.step.title}' again in {wait:.0f} s.", w.task.agent)
                    w.exchange.send(MessageType.RETRY_REQUESTED, w.task.agent, ORCHESTRATOR, f"{type(exc).__name__}: once more in {wait:.0f} s", w.task.key)
                    if w.cancel.wait(wait):
                        exc = RunCancelled("Stopped.")
                        break
                    w.step.attempts += 1
                    w.exchange.starts_again(w.task.key)
        except BaseException as problem:            # the thread must always answer, or the run would wait for ever
            exc = exc or problem
        finally:
            self.resources.give_back(w)
            results.put((w, exc))

    def _attempt(self, w: Working) -> BaseException | None:
        a = TaskAttempt(run_id=w.run.id, key=w.task.key, agent=w.task.agent, attempt=w.step.attempts, needs=list(w.task.needs), writes=w.task.may_write)
        self.repo.start_attempt(a)
        exc: BaseException | None = None
        try:
            w.task.work(w)
            if w.cancel.is_set():
                raise RunCancelled("Stopped.")
        except BaseException as problem:
            exc = problem
        a.finished_at = utcnow()
        a.status = "done" if exc is None else "timed_out" if w.given_up else "stopped" if isinstance(exc, (RunCancelled, LlmCancelled)) else "failed"
        a.detail = w.step.detail if exc is None else scrub(str(exc)) or type(exc).__name__
        self.repo.end_attempt(a)
        return exc

    # ------------------------------------------------------------------ results: the only place where the run changes
    def _merge(self, run: AgentRun, w: Working, step: RunStep) -> None:
        mine = vars(w.run)                          # not by attribute: what the task did not declare is hidden there
        changed = {f for f, old in w.before.items() if mine[f] is not old and mine[f] != old}
        wrong = changed - set(w.task.gives)
        if wrong:
            raise RuntimeError(f"The task '{w.task.key}' changed {', '.join(sorted(wrong))}, which is not its result.")
        for f in changed:
            setattr(run, f, mine[f])
            w.before[f] = mine[f]
        w.changed |= changed
        step.detail, step.writes, step.attempts = w.step.detail, w.step.writes, w.step.attempts

    def _keep(self, run: AgentRun, w: Working, step: RunStep, lock) -> None:
        with lock:
            if w.given_up:
                raise RunCancelled("Stopped.")
            self._merge(run, w, step)
            self.repo.save(run)

    def _finish(self, run: AgentRun, w: Working, exc: BaseException | None, step: RunStep, lock) -> BaseException | None:
        with lock:
            if exc is None:
                try:
                    self._merge(run, w, step)
                except RuntimeError as problem:
                    exc = problem
            step.attempts, step.writes, step.finished_at = w.step.attempts, w.step.writes, utcnow()
            if exc is None:
                step.status = StepStatus.DONE
                for f in w.changed & set(CONTEXT):
                    w.exchange.put(f, run.model_dump_json(include={f}), w.task.key, w.task.agent)
            else:
                step.status = StepStatus.FAILED
                step.detail = "stopped" if isinstance(exc, (RunCancelled, LlmCancelled)) else (scrub(str(exc)) or type(exc).__name__)
            self.repo.save(run)
        if exc is None:
            w.exchange.send(MessageType.TASK_COMPLETED, step.agent, ORCHESTRATOR, step.detail or step.title, step.key, evidence=w.refs)
            self.event(run, EventKind.TOOL, f"Finished: {step.title}. {step.detail}", step.agent)
        elif not isinstance(exc, (RunCancelled, LlmCancelled)):
            w.exchange.send(MessageType.TASK_FAILED, step.agent, ORCHESTRATOR, step.detail, step.key, priority=1)
            log.warning("task %s of run %s failed: %s", w.task.key, run.id, scrub(str(exc)))
            self.event(run, EventKind.SYSTEM, f"Failed: {step.title}. {step.detail}", step.agent)
        return exc


def _with_child(tasks: list[Task], child: Task, asked: dict[str, str]) -> list[Task]:
    """Everything that waits for the asking task also waits for what it asked for. Tasks asked for by the same one stay independent."""
    parent = child.needs[0]

    def also(t: Task) -> Task:
        if asked.get(t.key) == parent:
            return t
        if parent in t.needs:
            return replace(t, needs=(*t.needs, child.key))
        return replace(t, after=(*t.after, child.key)) if parent in t.after else t
    return [*(also(t) for t in tasks), child]


def temporary(exc: BaseException) -> bool:
    """A problem that may be gone in a moment: network, overload, rate limit."""
    if isinstance(exc, LlmError):
        return exc.retry
    if isinstance(exc, PolarionApiError):
        return exc.status in (429, 502, 503, 504)
    return isinstance(exc, TransportError)

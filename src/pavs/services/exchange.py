"""What the agents of one run share: messages, and which version of the shared context exists.

Agents have no direct line to each other. They hand a message to this module, and the receiver finds it when its own task runs.
The values of the context are parts of the run; here is only who made which version, so work based on an old one is recognised.
"""
from __future__ import annotations

import hashlib
import threading
from typing import Callable

from ..domain.agents import AgentRun
from ..domain.tasks import AgentMessage, ContextEntry, MessageType
from ..infra.redaction import scrub
from ..infra.storage import AgentRepository

MAX_MESSAGES = 500                      # from agents, per run; what the orchestrator itself records is not limited
# part of the run -> (name for people, scope). 'plan' is the list of checks, which is stored with the requirements
CONTEXT: dict[str, tuple[str, str]] = {
    "snapshot_id": ("project configuration", "project"), "discovery": ("overview of the server and the project", "project"),
    "plan": ("list of checks", "run"), "drafts": ("answers of the model", "agent"), "insights": ("explanations of the requirements", "run"), "manual": ("tests by hand", "run"),
    "rejected": ("proposals that cannot be used", "run"), "config_refs": ("names found in the project", "run"), "methods": ("how each check is done", "run"),
    "scenarios": ("workflow scenarios", "run"), "strategy": ("test strategy", "run"), "scripts": ("script findings", "run"), "api": ("API test results", "run"),
    "ui": ("what the browser showed", "run"), "test_run_id": ("test results", "run"), "areas": ("results by area", "run"), "untested": ("requirements without a verdict", "run"),
    "second": ("second readings", "run"), "plan_review": ("review of the plan", "run"), "review": ("review of the results", "run"),
    "evidence": ("evidence", "run"), "defects": ("defects", "run")}
LIFECYCLE = (MessageType.TASK_ASSIGNED, MessageType.TASK_STARTED, MessageType.TASK_COMPLETED, MessageType.TASK_FAILED, MessageType.TASK_REQUESTED, MessageType.TASK_REFUSED,
             MessageType.RETRY_REQUESTED, MessageType.APPROVAL_REQUIRED)


class RunView(AgentRun):
    """The copy of the run a task works on. Using a part of the context that the task did not declare is a program error,
    because nobody would notice that the part has changed meanwhile."""
    _hidden: frozenset[str] = frozenset()

    def __getattribute__(self, name: str):
        if name in CONTEXT and name in (object.__getattribute__(self, "__pydantic_private__") or {}).get("_hidden", ()):
            raise RuntimeError(f"This task uses '{name}' without declaring it.")
        return super().__getattribute__(name)

    @classmethod
    def of(cls, run: AgentRun, visible: set[str]) -> "RunView":
        v = cls.model_construct(**{f: getattr(run, f) for f in AgentRun.model_fields})
        v._hidden = frozenset(CONTEXT) - visible
        return v


class Exchange:
    def __init__(self, repo: AgentRepository, run_id: str, on_limit: Callable[[str], None] = lambda m: None) -> None:
        self.repo, self.run_id, self.on_limit = repo, run_id, on_limit
        self._lock = threading.RLock()
        self._versions: dict[str, list[ContextEntry]] = {}
        for e in repo.context(run_id):
            self._versions.setdefault(e.key, []).append(e)
        self._sent = sum(m.type not in LIFECYCLE for m in repo.messages(run_id))

    # ------------------------------------------------------------------ messages
    def send(self, type: MessageType, sender: str, receiver: str, content: str, task: str = "", evidence=(), data: dict | None = None, priority: int = 0) -> bool:
        """False: the limit of this run is reached and the message was not kept. The receiver then works without it."""
        with self._lock:
            if type not in LIFECYCLE:
                self._sent += 1
                if self._sent > MAX_MESSAGES:
                    if self._sent == MAX_MESSAGES + 1:
                        self.on_limit(f"The agents of this run have sent {MAX_MESSAGES} messages. Further ones are not kept.")
                    return False
            self.repo.add_message(AgentMessage(run_id=self.run_id, task=task, type=type, sender=sender, receiver=receiver, content=scrub(content) or "",
                                               priority=priority, evidence=list(evidence), data=_clean(data or {})))
            return True

    def inbox(self, agent: str) -> list[AgentMessage]:
        """What other agents told this one and is still true, the most important first. A repeated task gets it again."""
        with self._lock:
            mine = [m for m in self.repo.messages(self.run_id) if m.receiver == agent and m.type not in LIFECYCLE and m.status != "replaced"]
            self.repo.mark_messages([m.id for m in mine if m.status == "sent"], "read")
        return sorted(mine, key=lambda m: (-m.priority, m.id))

    def starts_again(self, task: str) -> None:
        """A repeated task says everything again, so what it said before no longer counts."""
        with self._lock:
            self.repo.mark_messages([m.id for m in self.repo.messages(self.run_id) if m.task == task and m.type not in LIFECYCLE and m.status != "replaced"], "replaced")

    # ------------------------------------------------------------------ context
    def version(self, key: str) -> int:
        with self._lock:
            return self._versions[key][-1].version if self._versions.get(key) else 0

    def put(self, key: str, value: str, task: str, agent: str) -> int:
        """A new version, unless the value is the same as before. `value`: any text that is equal exactly when the content is."""
        digest = hashlib.sha256(value.encode()).hexdigest()
        with self._lock:
            old = self._versions.setdefault(key, [])
            if old and old[-1].digest == digest:
                return old[-1].version
            e = ContextEntry(run_id=self.run_id, key=key, version=len(old) + 1, scope=CONTEXT[key][1], task=task, agent=agent, digest=digest)
            self.repo.add_context(e)
            old.append(e)
            return e.version

    def newer(self, key: str, version: int, ignore: set[str]) -> bool:
        """Somebody other than these tasks has made a newer version."""
        with self._lock:
            return any(e.version > version and e.task not in ignore for e in self._versions.get(key, []))


def _clean(x):
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    return scrub(x) if isinstance(x, str) else x

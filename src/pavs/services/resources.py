"""Who uses what right now. Reading is shared; creating test data has the project for itself; there is one browser.

One object for the whole application: agent tasks and the runs started on the other pages respect each other. It does not
reach further than this program: a second copy of it, or a person in Polarion, is not seen."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass

from ..domain.errors import ConfigurationError
from ..domain.tasks import acting

BROWSER = ("browser",)


@dataclass(frozen=True)
class Use:
    name: tuple[str, ...]
    alone: bool = False


def project_data(env_id: str, project_id: str, alone: bool = False) -> Use:
    return Use(("project", env_id, project_id), alone)


class Resources:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: dict[tuple[str, ...], dict[object, bool]] = {}      # name -> {owner: alone}

    def take(self, owner: object, uses: tuple[Use, ...]) -> bool:
        """All of them or none, so two tasks can never wait for each other."""
        with self._lock:
            for u in uses:
                others = {o: alone for o, alone in self._held.get(u.name, {}).items() if o is not owner}
                if others and (u.alone or any(others.values())):
                    return False
            for u in uses:
                self._held.setdefault(u.name, {})[owner] = u.alone
            return True

    def give_back(self, owner: object) -> None:
        with self._lock:
            for name in list(self._held):
                self._held[name].pop(owner, None)
                if not self._held[name]:
                    del self._held[name]

    @contextmanager
    def person(self, use: Use):
        """For work a person starts on another page. It does not wait: it says what is in the way. An agent's task holds its resources already."""
        if acting() is not None:
            yield
            return
        me = object()
        if not self.take(me, (use,)):
            raise ConfigurationError(f"Another run is working in project '{use.name[-1]}' right now, and one of the two creates or deletes test data. "
                                     "Nothing was started. Wait until it is finished, then try again.")
        try:
            yield
        finally:
            self.give_back(me)

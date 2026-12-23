"""Which server endpoints a run used. Only method, address, status and time are kept, never a body or a header."""
from __future__ import annotations

import re
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import unquote, urlsplit

from ...domain.models import Exchange, utcnow
from ...domain.testing import ApiCall, CheckResult, EndpointUse

MAX_CALLS = 40                          # per attempt
_ITEM = re.compile(r"/[A-Za-z][\w.]*-\d+(?=/|$)")


def endpoint(ex: Exchange) -> str:
    return unquote(urlsplit(ex.url).path) or "/"


def _only_here(fn):
    """A connection can be used by several tasks at once. A listener made here hears only the requests of this thread."""
    me = threading.get_ident()
    return lambda ex: fn(ex) if threading.get_ident() == me else None


class EndpointLog:
    """Counts the calls of a whole run."""

    def __init__(self) -> None:
        self._listener = _only_here(self._add)
        self._seen: Counter = Counter()
        self._on: list = []

    def attach(self, session) -> None:
        rec = session.transport.recorder if session is not None else None
        if rec is not None and rec not in self._on:
            rec.listeners.append(self._listener)
            self._on.append(rec)

    def detach(self) -> None:
        for rec in self._on:
            if self._listener in rec.listeners:
                rec.listeners.remove(self._listener)
        self._on = []

    def _add(self, ex: Exchange) -> None:
        path = "/repo/(configuration files)" if ex.provider == "svn" else _ITEM.sub("/{id}", endpoint(ex))
        self._seen[(ex.provider, ex.method, path, ex.status)] += 1

    def uses(self) -> list[EndpointUse]:
        return [EndpointUse(provider=p, method=m, endpoint=e, status=s, count=n)
                for (p, m, e, s), n in sorted(self._seen.items(), key=lambda kv: tuple(str(x) for x in kv[0]))]


class Watch:
    """One attempt: when it ran, which test Work Items it made and what it called."""

    def __init__(self) -> None:
        self.started, self.finished = utcnow(), None
        self.objects: list[str] = []
        self.calls: list[ApiCall] = []

    def stamp(self, r: CheckResult) -> CheckResult:
        r.started_at, r.finished_at, r.objects, r.calls = self.started, self.finished or utcnow(), list(self.objects), list(self.calls)
        return r


@contextmanager
def watch(session, created: list):
    """`created`: the list the test Work Items are added to."""
    w, first, rec = Watch(), len(created), session.transport.recorder

    def add(ex: Exchange) -> None:
        if len(w.calls) < MAX_CALLS:
            w.calls.append(ApiCall(method=ex.method, endpoint=endpoint(ex), status=ex.status, duration_ms=ex.duration_ms, at=ex.at))
    listener = _only_here(add)
    rec.listeners.append(listener)
    try:
        yield w
    finally:
        rec.listeners.remove(listener)
        w.finished, w.objects = utcnow(), [a.ref for a in created[first:]]


def overlaps(r: CheckResult, at: datetime, slack) -> bool:
    return r.started_at is not None and r.finished_at is not None and r.started_at - slack <= at <= r.finished_at + slack

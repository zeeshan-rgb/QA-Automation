"""Excluded servers: addresses this installation must never connect to.

Enforced where connections are opened (`services/connections.py`), so it holds for every page, the command line and
every agent. The list is a local setting: server names identify customers and do not belong in the source code.
"""
from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase
from urllib.parse import urlparse

from ..domain.errors import ConfigurationError, ServerExcluded
from ..infra.storage import AuditLog, Database
from .roles import Action, RoleService

KEY = "excluded_servers"
_ENTRY = re.compile(r"^[a-z0-9*?][a-z0-9.*?:_-]*$")


class AccessPolicy:
    def __init__(self, db: Database, audit: AuditLog) -> None:
        self.db, self.audit = db, audit
        self.roles: RoleService | None = None

    def excluded(self) -> list[str]:
        rows = self.db.query("SELECT value FROM app_settings WHERE key=?", (KEY,))
        return json.loads(rows[0][0]) if rows else []

    def set_excluded(self, entries: list[str]) -> list[str]:
        """Host names. `example.com` also covers every host below it; `*` and `?` are wildcards."""
        if self.roles is not None:
            self.roles.require(Action.MANAGE_ENVIRONMENTS)
        clean = sorted({self._host_of(e) for e in entries if e.strip()})
        with self.db.tx() as c:
            c.execute("INSERT INTO app_settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (KEY, json.dumps(clean)))
        self.audit.record("servers.exclude", "ok", detail={"count": len(clean)})
        return clean

    @staticmethod
    def _host_of(entry: str) -> str:
        e = entry.strip().lower()
        if "//" in e:
            e = urlparse(e).hostname or ""
        e = e.split("/", 1)[0].rstrip(".")
        if not _ENTRY.match(e) or not re.search(r"[a-z0-9]", e):
            raise ConfigurationError(f"'{entry.strip()}' is not a server name. Enter for example: polarion.example.com")
        return e

    def excluded_by(self, url: str) -> str | None:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
        for e in self.excluded():
            if fnmatchcase(host, e) or fnmatchcase(host, "*." + e):
                return e
        return None

    def check(self, url: str) -> None:
        entry = self.excluded_by(url)
        if entry:
            self.audit.record("environment.connect", "excluded", target=url, detail={"entry": entry})
            raise ServerExcluded(f"This server is excluded from testing (entry '{entry}' in the list of excluded servers). Nothing was sent to it.")

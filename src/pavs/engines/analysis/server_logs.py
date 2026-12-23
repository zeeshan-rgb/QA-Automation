"""Reads Polarion server logs from a folder: script executions (`log4j-scripts-*.log`) and errors (`log4j-errors-*.log`). Read-only.

Line format and the texts of the script log are those of Polarion 2606 (log4j2.xml, ScriptRunner):

    2026-01-31 18:49:08,021 [<thread> | cID:<request> | u:<user> | i:<object>] INFO  <logger> - <text>
    Starting execution of [<script>]
    Script output:
    Evaluation of [<script>] returned < <value> >
    Execution of [<script>] has ended after <n> ms. with status <OK | WITH_WARNING | FAILED | CANCELLED>

The status says only whether the engine could run the script. A script that catches its own error ends with OK, so what it printed
is looked at as well. Neither shows that the script did its job: that is visible on the Work Item.
"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ...domain.errors import ConfigurationError
from ...domain.tasks import Permission, require

SCRIPTS, ERRORS = "log4j-scripts-", "log4j-errors-"
MAX_READ = 30 * 1024 * 1024             # from the end of a file
MAX_FILES = 12                          # the newest ones, per kind
ANY_ZONE = timedelta(hours=15)          # the log does not say its time zone; none is further from UTC than 14 hours
MAX_LINES, MAX_TEXT = 60, 2_000         # kept per script execution / per entry
_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)[,.](\d{3}) \[(.*?)\]\s+(TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\s+(?:\([^)]*\)\s+)?(\S+) - (.*)$")
_NAME = re.compile(r"^log4j-(?:scripts|errors)-[\w.-]+\.log(?:\.[\w-]+)?$")
_START = re.compile(r"^Starting execution of \[(.+)\]$")
_VALUE = re.compile(r"^Evaluation of \[(.+?)\] returned < ?(.*?) ?>$", re.S)
_END = re.compile(r"^Execution of \[(.+)\] has ended after (\d+) ms\. with status (.+)$")
_ERROR_WORD = re.compile(r"^\W*(?:error|fatal)\b|\[(?:error|fatal)\]|\b\w*(?:Exception|Error):", re.I)
NOTHING = ("null", "undefined", "")


@dataclass
class Entry:
    at: datetime                        # as written: the clock of the server, without a time zone
    thread: str
    request: str
    user: str
    item: str
    level: str
    source: str
    text: str
    file: str
    line: int


@dataclass
class Execution:
    """One script execution as the log tells it."""
    first: Entry
    script: str
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    returned: str = ""
    status: str = ""
    duration_ms: int | None = None
    item: str = ""

    @property
    def text(self) -> str:
        return "\n".join([self.item, self.returned, *self.lines, *self.errors])


@dataclass
class LogFiles:
    files: list[str]
    executions: list[Execution]
    errors: list[Entry]
    cut: list[str]                      # files of which only the end was read
    unreadable: list[str]


def folder_of_repository(repo: str | Path) -> Path | None:
    """<root>/data/svn/repo -> <root>/data/logs/main, if it exists: the default place on Windows and Linux."""
    p = Path(repo)
    logs = p.parent.parent / "logs" / "main" if p.parent.name == "svn" else None
    return logs if logs is not None and logs.is_dir() else None


def _time(m: re.Match | None) -> datetime | None:
    try:
        return datetime.fromisoformat(f"{m[1]}.{m[2]}") if m else None
    except ValueError:                                              # looks like a date and is none
        return None


def parse(lines, file: str = "", first_line: int = 1, since: str = ""):
    """Entries of a log. A line without a date belongs to the entry before it (a stack trace, or a text with line breaks).

    `since`: older entries, by the date as it is written ('2026-01-31 18:49:08'), are passed over without being read."""
    cur: Entry | None = None
    old = False
    for n, raw in enumerate(lines, first_line):
        if since and raw[:2] == "20" and raw[4:5] == "-":
            old = raw[:19] < since
        if old:
            continue
        raw = raw.rstrip("\r\n")
        m = _LINE.match(raw)
        at = _time(m)
        if at is None:
            if cur is not None and len(cur.text) < MAX_TEXT:
                cur.text += "\n" + raw
            continue
        if cur is not None:
            yield cur
        thread, *more = m[3].split(" | ")
        ctx = {k: v for k, sep, v in (x.partition(":") for x in more) if sep}
        cur = Entry(at, thread, ctx.get("cID", ""),
                    ctx.get("u", ""), ctx.get("i", ""), m[4], m[5], m[6][:MAX_TEXT], file, n)
    if cur is not None:
        yield cur


def executions(entries) -> list[Execution]:
    """Script executions, also nested ones: a script that saves something can start a Save Hook in the same thread."""
    out: list[Execution] = []
    running: dict[tuple[str, str], list[Execution]] = defaultdict(list)
    for e in entries:
        stack = running[(e.file, e.thread)]
        if stack and e.request != stack[-1].first.request:          # the thread serves another request now: the old one never ended
            stack.clear()
        if m := _START.match(e.text):
            x = Execution(e, m[1], item=e.item)
            out.append(x)
            stack.append(x)
            continue
        if not stack:
            continue
        m = _VALUE.match(e.text) or _END.match(e.text)
        if m and any(x.script == m[1] for x in stack):
            while stack[-1].script != m[1]:                         # started inside and never ended
                stack.pop()
            if m.re is _END:
                x = stack.pop()
                x.duration_ms, x.status = int(m[2]), m[3].strip()
            else:
                stack[-1].returned = "" if m[2].strip() in NOTHING else m[2].strip()
            continue
        top = stack[-1]
        top.item = top.item or e.item
        if e.text != "Script output:" and e.text.strip(" _-=*"):
            if len(top.lines) < MAX_LINES:
                top.lines.append(e.text)
            if (e.level in ("ERROR", "FATAL") or _ERROR_WORD.search(e.text)) and len(top.errors) < MAX_LINES:
                top.errors.append(e.text)
    return out


def _pick(folder: Path, prefix: str, since: datetime) -> list[Path]:
    """Files that can hold entries after `since`. A file changed before that cannot; one day of room, because copying may shift the date."""
    found = []
    for p in folder.iterdir():
        if p.name.startswith(prefix) and _NAME.match(p.name) and p.is_file() and not p.is_symlink():
            changed = p.stat().st_mtime
            if changed >= since.timestamp() - 86_400:
                found.append((changed, p))
    return [p for _t, p in sorted(found, key=lambda x: (x[0], x[1].name))[-MAX_FILES:]]


def read_folder(folder: str | Path, since: datetime) -> LogFiles:
    """Everything the script and error logs of this folder can say about the time after `since`."""
    require(Permission.READ_LOGS)
    root = Path(folder)
    if not root.is_dir():
        raise ConfigurationError(f"This log folder does not exist or cannot be opened: {folder}")
    out = LogFiles([], [], [], [], [])
    try:
        picked = [(prefix, p) for prefix in (SCRIPTS, ERRORS) for p in _pick(root, prefix, since)]
    except OSError as exc:
        raise ConfigurationError(f"The log folder cannot be read: {exc.strerror or type(exc).__name__}") from None
    first = f"{since.astimezone(timezone.utc) - ANY_ZONE:%Y-%m-%d %H:%M:%S}"
    for prefix, p in picked:
        try:
            with p.open("rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - MAX_READ))
                data = f.read(MAX_READ)
        except OSError as exc:                                      # one locked file must not hide the others
            out.unreadable.append(f"{p.name}: {exc.strerror or type(exc).__name__}")
            continue
        lines = data.decode("utf-8", "replace").split("\n")
        if size > MAX_READ:
            out.cut.append(p.name)
            lines = lines[1:]                                       # the first line is only a part
        entries = parse(lines, p.name, since=first)
        out.files.append(p.name)
        if prefix == SCRIPTS:
            out.executions += executions(entries)
        else:
            out.errors += [e for e in entries if e.level in ("ERROR", "FATAL")]
    return out

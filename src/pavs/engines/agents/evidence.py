"""Evidence & Log Analysis: which server log entries belong to which test, and what evidence is missing. No AI, no verdict.

An entry belongs to a test when it names a test Work Item, came with the same server request, or was made by the same account while
the test ran. The reason is kept with the entry, because the last one is only a good guess. That a script ran and ended with
status OK is never called a success here.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from ...domain.browser import UiInspection, UiPageState
from ...domain.enums import TestStatus
from ...domain.evidence import EvidenceReport, LogProblem, LogReading, Match, ScriptRun, ScriptState
from ...domain.testing import CheckResult, TestRunRecord
from ...domain.workflow import Scenario, ScenarioKind
from ...infra.redaction import scrub_log
from ..analysis.server_logs import Entry, Execution, LogFiles
from ..testing.calls import overlaps

SLACK = timedelta(seconds=2)            # the server writes the entry a moment before or after the answer arrives
SAME_REQUEST = timedelta(minutes=10)    # request ids start again when the server restarts
KEEP = 200                              # entries kept with a run
STEP = 15 * 60                          # time zones differ by multiples of 15 minutes ...
FARTHEST = timedelta(hours=14)          # ... and by this much from UTC at most: anything beyond is another day, not another zone
NO_FOLDER = ("no log folder is known. For a Polarion on this computer it is found by itself; for another server ask its administrator for a copy of "
             "log4j-scripts-*.log and log4j-errors-*.log and choose that folder")


@dataclass
class Clock:
    """Turns a time as written in the log into a real one."""
    offset: timedelta | None            # None: unknown
    local: bool = False
    text: str = ""

    def __call__(self, at: datetime) -> datetime | None:
        if self.local:
            return at.astimezone(timezone.utc)      # a time without zone means this computer
        return None if self.offset is None else (at - self.offset).replace(tzinfo=timezone.utc)


class _Named:
    """Which attempts a text belongs to, because it names their test Work Item. All ids are looked for in one pass."""

    def __init__(self, attempts: list[CheckResult]) -> None:
        self.of: dict[str, list[CheckResult]] = {}
        for a in attempts:
            for ref in dict.fromkeys(a.objects):
                self.of.setdefault(ref, []).append(a)
        self.order = {id(a): i for i, a in enumerate(attempts)}
        self.any = re.compile(rf"(?<![\w-])(?:{'|'.join(sorted(map(re.escape, self.of), key=len, reverse=True))})(?![\w-])") if self.of else None

    def __call__(self, text: str) -> list[CheckResult]:
        if self.any is None:
            return []
        found = {id(a): a for ref in set(self.any.findall(text)) for a in self.of[ref]}
        return sorted(found.values(), key=lambda a: self.order[id(a)])


def find_clock(files: LogFiles, attempts: list[CheckResult], same_computer: bool, named: _Named | None = None) -> Clock:
    """On this computer the clocks are the same. For copied files the time zone follows from entries that name a test Work Item."""
    if same_computer:
        return Clock(None, True, "the server runs on this computer, so its clock is the same")
    named = named or _Named(attempts)
    votes: Counter = Counter()
    for at, text in [(x.first.at, x.text) for x in files.executions] + [(e.at, e.item + "\n" + e.text) for e in files.errors]:
        for a in named(text):
            if a.started_at and a.finished_at:
                start = a.started_at.astimezone(timezone.utc).replace(tzinfo=None)
                shift = round((at - start).total_seconds() / STEP) * STEP
                if abs(shift) <= FARTHEST.total_seconds() and start - SLACK <= at - timedelta(seconds=shift) <= start + (a.finished_at - a.started_at) + SLACK:
                    votes[shift] += 1
    if not votes:
        return Clock(None, text="the time zone of the server is not known, so only entries that name a test Work Item are used")
    shift = votes.most_common(1)[0][0]
    h, m = divmod(abs(shift) // 60, 60)
    return Clock(timedelta(seconds=shift), text=f"the server writes UTC{'-' if shift < 0 else '+'}{h:02}:{m:02}; found from {sum(votes.values())} entries that name a test Work Item")


def _tests(at: datetime, real: datetime | None, named: list[CheckResult], user: str, request: str, attempts: list[CheckResult], accounts: list[str],
           requests: dict[str, list[tuple[datetime, str]]]) -> tuple[list[str], Match | None]:
    if named:
        return [a.check_id for a in named], Match.NAMED
    same = [t for seen, t in requests.get(request, []) if request and abs(seen - at) <= SAME_REQUEST]
    if same:
        return list(dict.fromkeys(same)), Match.REQUEST
    if real is not None and user and user in accounts:
        return [a.check_id for a in attempts if overlaps(a, real, SLACK)], Match.TIME
    return [], None


def _script(x: Execution, at: datetime, file_user: str) -> ScriptRun:
    clean = scrub_log
    state = ScriptState.OPEN if not x.status else ScriptState.NOT_OK if x.status != "OK" else ScriptState.ERRORS if x.errors else ScriptState.ENDED
    return ScriptRun(script=x.script, state=state, status=x.status, at=at, user=file_user, item=x.item, request=x.first.request, duration_ms=x.duration_ms,
                     returned=clean(x.returned), lines=[clean(s) for s in x.lines], errors=[clean(s) for s in x.errors], file=x.first.file, line=x.first.line)


def read(files: LogFiles, rec: TestRunRecord, same_computer: bool, folder: str, chosen: bool) -> LogReading:
    """The entries of this run. What other people did at the same time is counted and left out."""
    attempts = [a for a in rec.attempts if a.started_at]
    named = _Named(attempts)
    clock = find_clock(files, attempts, same_computer, named)
    out = LogReading(folder=folder, chosen_by_person=chosen, files=files.files, clock=clock.text)
    start, end = rec.started_at - SLACK, (rec.finished_at or rec.started_at) + SLACK
    requests: dict[str, list[tuple[datetime, str]]] = {}
    for x in files.executions:                              # first the sure ones, because they tell which requests were ours
        for a in named(x.text) if x.first.request else ():
            requests.setdefault(x.first.request, []).append((x.first.at, a.check_id))

    def mine(e: Entry, text: str) -> tuple[datetime, list[str], Match] | None:
        real = clock(e.at)
        during = real is not None and start <= real <= end
        if (real is not None and not during) or not start - FARTHEST <= e.at.replace(tzinfo=timezone.utc) <= end + FARTHEST:
            return None                                     # ids can come back when a project is created again
        tests, how = _tests(e.at, real, named(text), e.user, e.request, attempts, rec.accounts, requests)
        if how is not None:
            return real or e.at.replace(tzinfo=timezone.utc), tests, how
        out.unrelated += during
        return None
    for x in files.executions:
        if hit := mine(x.first, x.text):
            s = _script(x, hit[0], x.first.user)
            s.tests, s.match = hit[1], hit[2]
            out.scripts.append(s)
    for e in files.errors:
        if hit := mine(e, e.item + "\n" + e.text):
            out.errors.append(LogProblem(at=hit[0], level=e.level, source=e.source, text=scrub_log(e.text), user=e.user, request=e.request, file=e.file, line=e.line, tests=hit[1], match=hit[2]))
    out.left_out = max(0, len(out.scripts) - KEEP) + max(0, len(out.errors) - KEEP)
    out.scripts, out.errors = sorted(out.scripts, key=lambda s: s.at)[:KEEP], sorted(out.errors, key=lambda e: e.at)[:KEEP]
    return out


def script_name(s: str) -> str:
    """'PolarionScriptFunction (x.js)' and '<project>/x.js' both name the script 'x'."""
    m = re.search(r"\(([^()]+)\)\s*$", s)
    return PurePosixPath((m[1] if m else s).replace("\\", "/")).name.lower().removesuffix(".js")


def expected_scripts(s: Scenario) -> list[str]:
    """Script files the server has to run for this action."""
    return [x for x in [*s.conditions, *s.side_effects] if "script" in x.lower() and x.rstrip().endswith(")")]


def missing(rec: TestRunRecord, scenarios: list[Scenario], log: LogReading, cut: list[str], unreadable: list[str], ui: UiInspection | None) -> list[str]:
    """Evidence a reader would expect and that is not there."""
    out = [f"{r.requirement_label or r.check_id}: '{r.name}' passed without recorded evidence" for r in rec.results if r.status == TestStatus.PASS and not r.evidence and not r.mechanism.strip("- ")]
    done = {a.check_id: a for a in rec.attempts}
    ran = {(t, script_name(x.script)) for x in log.scripts for t in x.tests}
    for s in scenarios:
        a = done.get(s.id)
        wanted = expected_scripts(s) if s.kind == ScenarioKind.ALLOWED and a is not None and a.status == TestStatus.PASS else []
        for x in wanted:
            if log.problem:
                out.append(f"{s.title}: whether the server ran {x} is not shown, because the script log was not read")
            elif (s.id, script_name(x)) not in ran:
                out.append(f"{s.title}: the script log holds no execution of {x} for this test")
    if log.problem:
        out.append(f"Server logs were not read: {log.problem}")
    elif not any(f.startswith("log4j-scripts-") for f in log.files):
        out.append("The log folder holds no script log (log4j-scripts-*.log) from the time of this run. Polarion creates it with the first script it runs")
    if log.left_out:
        out.append(f"{log.left_out} further log entries of this run were not kept: at most {KEEP} are")
    out += [f"{f} is very large: only its end was read, so earlier entries may be missing" for f in cut] + [f"Log file not readable: {x}" for x in unreadable]
    for p in ui.pages if ui else []:
        if p.state == UiPageState.OK and not p.shots:
            out.append(f"{p.target.label}: no screenshot was taken")
    return out


def collect(rec: TestRunRecord, scenarios: list[Scenario], ui: UiInspection | None, files: LogFiles | None, *, folder: str = "", chosen: bool = False,
            same_computer: bool = False, problem: str = "") -> EvidenceReport:
    """`files` is None when no log could be read; `problem` then says why."""
    log = read(files, rec, same_computer, folder, chosen) if files is not None else LogReading(folder=folder, chosen_by_person=chosen, problem=problem or NO_FOLDER)
    return EvidenceReport(log=log, gaps=missing(rec, scenarios, log, files.cut if files else [], files.unreadable if files else [], ui))

"""The report of an agent run: composed once from what was recorded, then written as HTML, PDF, Excel or JSON.

Nothing is worded by a model here. What a model wrote is in a section of its own, marked as advice. Texts that are cut in the PDF say so.
"""
from __future__ import annotations

import base64
import html
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import APP_NAME, __version__
from ..domain.agents import AgentRun, EventKind, RunEvent, TokenUsage
from ..domain.browser import UiPageState
from ..domain.enums import TestOrigin, TestStatus
from ..domain.evidence import LogProblem, ScriptRun, ScriptState
from ..domain.models import utcnow
from ..domain.requirements import Requirement, TestCase
from ..domain.tasks import AgentMessage, ContextEntry, MessageType
from ..domain.testing import CheckResult, TestArtifact, TestRunRecord
from ..infra.redaction import scrub
from .exporters import STATUS_COLOR, STATUS_LABEL, _header, _s

ADVICE = "Written by an AI model to help the reader. It is not a result, and nothing in this report was decided by it."
STATE_TEXT = {ScriptState.ENDED: "ran to the end, no error printed", ScriptState.ERRORS: "ran to the end, but printed an error",
              ScriptState.NOT_OK: "did not end cleanly", ScriptState.OPEN: "no end recorded"}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
ROUTINE = (MessageType.TASK_ASSIGNED, MessageType.TASK_STARTED, MessageType.TASK_COMPLETED)
NOT_REVIEWED = "not reviewed"
SECOND_TEXT = {True: "the same", False: "DIFFERENT", None: "no second source"}
PDF_CELL, XLSX_CELL = 1_200, 32_000


@dataclass
class Table:
    head: list[str]
    rows: list[list[Any]]
    widths: list[int]                   # relative
    status: int | None = None           # the column that holds a TestStatus value


@dataclass
class Picture:
    file: Path
    caption: str


@dataclass
class Section:
    title: str
    notes: list[str] = field(default_factory=list)
    table: Table | None = None
    pictures: list[Picture] = field(default_factory=list)
    advice: bool = False                # text of a model


@dataclass
class ReportData:
    run: AgentRun
    record: TestRunRecord
    requirements: list[Requirement]
    cases: list[TestCase]
    objects: list[TestArtifact]
    events: list[RunEvent]
    usage: TokenUsage
    shots: Path                         # folder of the screenshots
    messages: list[AgentMessage] = field(default_factory=list)
    context: list[ContextEntry] = field(default_factory=list)
    models: dict[str, str] = field(default_factory=dict)        # agent -> provider and model


# ---------------------------------------------------------------- what belongs to a result
class _Refs:
    """Short names for pieces of evidence: S screenshot, L log entry, A attempt on the server, D defect."""

    def __init__(self, d: ReportData) -> None:
        self.d = d
        self.shots = [(f"S{i}", p, s) for i, (p, s) in enumerate(((p, s) for p in (d.run.ui.pages if d.run.ui else []) for s in p.shots), 1)]
        log = d.run.evidence.log if d.run.evidence else None
        self.logs: list[tuple[str, ScriptRun | LogProblem]] = [(f"L{i}", x) for i, x in enumerate([*log.scripts, *log.errors] if log else [], 1)]
        self.attempts = [(f"A{i}", a) for i, a in enumerate((a for a in d.record.attempts if a.started_at), 1)]

    def of(self, r: CheckResult) -> list[str]:
        mine = {r.check_id} | {s.id for s in self.d.run.scenarios if r.check_id in s.case_ids}
        seen = "\n".join([r.name, r.actual, *r.evidence])
        named = lambda label: re.search(rf"(?<![\w-]){re.escape(label)}(?![\w-])", seen) is not None  # noqa: E731
        return ([ref for ref, a in self.attempts if a.check_id in mine] + [ref for ref, x in self.logs if mine & set(x.tests)]
                + [ref for ref, p, _s in self.shots if named(p.target.label)] + [x.id for x in self.d.run.defects or [] if r.check_id in x.results])


def _when(t) -> str:
    return f"{t.astimezone():%Y-%m-%d %H:%M:%S}" if t else "-"


def untested(d: ReportData) -> list[tuple[str, str, str]]:
    """(requirement, what, why): everything a reader could think was tested, and was not."""
    labels = {r.id: r.label for r in d.requirements}
    ran = {r.check_id for r in d.record.results}
    out = [(r.requirement_label, r.name, r.actual) for r in d.record.results if r.status in (TestStatus.BLOCKED, TestStatus.NOT_TESTABLE)]
    out += [(labels.get(c.requirement_id, ""), c.title, "not approved" + (" (proposed by AI)" if c.origin == TestOrigin.AI_PROPOSED else "")) for c in d.cases if c.id not in ran]
    tried = {a.check_id for a in d.record.attempts}
    for s in d.run.scenarios:
        if s.why_not or (s.id not in tried and not any(i in tried for i in s.decides)):
            out.append((", ".join(s.requirements), s.title, s.why_not or ("not tried on test data: the run was read-only" if d.run.mode.value == "inspect" else "not in the approved plan")))
    out += [(m.requirement_label, m.title, "to be tested by hand (proposed by AI)") for m in d.run.manual]
    known = {x[0] for x in out}
    out += [(x, "the whole requirement", "no check reached a verdict") for x in d.run.untested if x not in known]
    return list(dict.fromkeys(out))


def traced(d: ReportData, refs: _Refs) -> list[dict]:
    """Requirement -> conclusion -> results -> evidence. The one place this is put together, for every format."""
    review, out = d.run.review, []
    by_id = {r.check_id: r for r in d.record.results}
    concluded = {q.requirement_id: q for q in review.requirements} if review else {}
    for r in d.requirements:
        q = concluded.get(r.id)
        ids = q.checks if q else [x.check_id for x in d.record.results if x.requirement_id == r.id or not x.requirement_id and r.label in x.requirement_label.split(", ")]
        rows = []
        for x in (by_id[i] for i in ids if i in by_id):
            seen = review.of(x.check_id) if review else None
            rows.append({"check_id": x.check_id, "check": x.name, "result": x.status.value, "conclusion": seen.conclusion.value if seen else NOT_REVIEWED, "rests_on": seen.basis.value if seen else "",
                         "confirmed": seen.confirmed if seen else [], "objections": seen.objections if seen else [], "actual": x.actual, "evidence": x.evidence, "references": refs.of(x)})
        out.append({"requirement_id": r.id, "requirement": r.label, "text": " / ".join([r.text, *r.acceptance_criteria]), "conclusion": q.conclusion.value if q else NOT_REVIEWED, "why": q.why if q else [], "results": rows})
    return out


# ---------------------------------------------------------------- the sections
def compose(d: ReportData) -> list[Section]:
    run, rec, refs = d.run, d.record, _Refs(d)
    text = {r.id: " / ".join([r.text, *r.acceptance_criteria]) for r in d.requirements}
    named = {r.label: text[r.id] for r in d.requirements}
    words = lambda r: text.get(r.requirement_id) or "\n".join(named[x] for x in r.requirement_label.split(", ") if x in named)  # noqa: E731
    c = rec.counts()
    open_ = untested(d)
    log = run.evidence.log if run.evidence else None
    left = [a for a in d.objects if a.deleted_at is None]
    out = [Section("Summary", [
        f"{rec.verdict}: {c['pass']} passed, {c['fail']} failed, {c['partial_pass']} partly confirmed, {c['blocked']} blocked, {c['not_testable']} not testable, {c['error']} interrupted.",
        f"Defects found: {len(run.defects)}." if run.defects is not None else "Defects were not analysed in this run.",
        f"Not tested: {len(open_)} item(s), listed below." if open_ else "Everything in the plan was tested.",
        (f"Test Work Items: {len(d.objects)} created, {len(d.objects) - len(left)} deleted again" + (f". STILL IN POLARION: {', '.join(a.ref for a in left)}." if left else ".")) if d.objects else
        "Nothing was created or changed in Polarion.",
        "No Polarion configuration and no project file was changed, and no commit was made: this program does neither."])]
    if run.review:
        out[0].notes.insert(1, f"Conclusions of the QA Reviewer about {len(run.review.requirements)} requirement(s): " + (", ".join(f"{n} {k}" for k, n in run.review.counts().items()) or "none")
                            + f". It held back {len(run.review.held_back)} result(s) and found {len(run.review.contradictions)} contradiction(s), {len(run.review.open)} of them open.")
    trace = traced(d, refs)
    if trace:
        rows = []
        for q in trace:
            for x in q["results"] or [None]:
                rows.append([q["requirement"], q["text"], q["conclusion"], "no check was run", "-", "-", "-", " ".join(q["why"]), "-"] if x is None else
                            [q["requirement"], q["text"], q["conclusion"], f"{x['check']}\n[{x['check_id']}]", STATUS_LABEL[TestStatus(x["result"])], x["conclusion"] + (f"\n{x['rests_on']}" if len(x["rests_on"]) > 1 else ""),
                             "\n".join([x["actual"], *x["evidence"]]), "; ".join(x["objections"] or x["confirmed"]) or "-", ", ".join(x["references"]) or "-"])
        out.append(Section("Requirements and their evidence", [
            "From each requirement to its results and their evidence. The conclusion is made by the QA Reviewer with fixed rules: it can hold a result back and never makes a PASS or FAIL. The result of the test engine stays next to it.",
            *(f"{q['requirement']}: {q['conclusion']}. {' '.join(q['why'])}" for q in trace if q["why"])], Table(
            ["Requirement", "Requirement text", "Conclusion", "Check", "Result", "QA Reviewer, and what it rests on", "Evidence", "What the reviewer found", "References"], rows, [14, 28, 16, 28, 13, 20, 44, 34, 13])))
    if run.review and run.review.contradictions:
        out.append(Section("Contradicting findings", ["Both findings are kept. An open one needs the decision of a person."], Table(
            ["Requirement", "Check", "First finding", "Second finding", "Where the difference can come from", "State"],
            [[x.requirement_label, x.title, f"{x.first_source}: {x.first}", f"{x.second_source}: {x.second}", x.reason, x.settled or "open"] for x in run.review.contradictions], [16, 32, 36, 36, 44, 30])))
    if run.evidence and run.evidence.gaps:
        out.append(Section("Missing evidence", ["Evidence that a reader would expect and that is not there. It does not change a result.", *run.evidence.gaps]))
    out.append(Section("Results", ["Every status comes from an executed check of the test engine. References: A attempt on the server, L log entry, S screenshot, D defect."], Table(
        ["Requirement", "Requirement text", "Test case", "Check", "Status", "Expected", "Actual", "Evidence", "References"],
        [[r.requirement_label or r.group, words(r), r.check_id, r.name, r.status.value, r.expected, r.actual, "\n".join(r.evidence), ", ".join(refs.of(r))] for r in rec.results],
        [16, 32, 15, 30, 13, 28, 28, 42, 14], 4)))
    if run.defects:
        out.append(Section("Defects", ["Found by comparing results, configuration and server log. 'proven': read directly in the configuration or an answer of the server. 'likely': something was found that explains it. "
                                       "'open': the cause is not known. Suggestions are not carried out by this program."], Table(
            ["No.", "Severity", "Kind", "Defect", "Cause", "Certainty", "Requirements", "Affected configuration", "Suggestion", "Regression risk"],
            [[x.id, x.severity, x.kind.value, x.title + (f"\nPassed in the run of {x.since}" if x.since else ""), x.cause, x.basis.value, ", ".join(x.requirements), "\n".join(x.affected), x.suggestion, "\n".join(x.risks)] for x in run.defects],
            [8, 12, 17, 27, 34, 13, 17, 28, 30, 28])))
    if open_:
        out.append(Section("Not tested", [], Table(["Requirement", "What", "Why"], [list(x) for x in open_], [16, 60, 60])))
    if run.strategy and run.strategy.requirements:
        out.append(Section("Test strategy", ["Rated with fixed rules before the run. A gap is something the plan does not test; it is not a result.",
                                             *([f"A model was asked about {run.strategy.asked} requirement(s) with gaps; {run.strategy.proposed} of its proposals were usable."] if run.strategy.asked else [])], Table(
            ["Requirement", "Risk", "Why", "Checks", "Gaps"],
            [[s.requirement_label, s.risk, "\n".join(s.why), ", ".join(f"{n} {k}" for k, n in s.kinds.items()) or "none", "\n".join(s.gaps)] for s in run.strategy.requirements], [18, 10, 50, 24, 70])))
    if run.plan_review and run.plan_review.remarks:
        out.append(Section("Review of the plan", [f"The QA Reviewer looked at {run.plan_review.checks} check(s) with fixed rules before the approval. Remarks are not results."], Table(
            ["Requirement", "Check", "Remark"], [[x.requirement_label, x.title, x.text] for x in run.plan_review.remarks], [18, 40, 90])))
    if run.second:
        out.append(Section("Checks, read a second time", ["Asked again through an API the first reading did not use. This changes no result. Where the two differ, a person has to look."], Table(
            ["Requirement", "Check", "First reading", "Second reading", "Outcome"], [[s.requirement_label, s.title, s.first, s.second, SECOND_TEXT[s.agrees]] for s in run.second], [18, 40, 40, 50, 22])))
    if run.api and run.api.notes:
        out.append(Section("Not asked through the REST API", list(run.api.notes)))
    if refs.attempts:
        out.append(Section("Attempts on the server", ["What was tried on temporary Work Items or as a test account, with the requests that were sent."], Table(
            ["Ref.", "Started", "Attempt", "Status", "What happened", "Test Work Items", "API requests"],
            [[ref, _when(a.started_at), a.name, a.status.value, a.actual, ", ".join(a.objects), "\n".join(f"{x.method} {x.endpoint} -> {x.status or 'no answer'}" for x in a.calls)] for ref, a in refs.attempts],
            [7, 18, 32, 12, 32, 18, 60], 3)))
    if log is not None:
        notes = [f"Not read: {log.problem}."] if log.problem else [
            f"Folder: {log.folder}" + (" (chosen by a person)" if log.chosen_by_person else ""), f"Files read: {', '.join(log.files) or 'none from the time of this run'}", f"Time: {log.clock}",
            *([f"Left out, because they belong to somebody else: {log.unrelated} log entries of the same time."] if log.unrelated else []), "An entry only shows that a script ran and how it ended. Whether it did its job is judged by what changed."]
        rows = [[ref, _when(x.at), f"script {x.script}" if isinstance(x, ScriptRun) else f"{x.level} {x.source}",
                 STATE_TEXT[x.state] + (f" ({x.status}, {x.duration_ms} ms)" if x.status else "") if isinstance(x, ScriptRun) else "",
                 "\n".join([*([f"returned: {x.returned}"] if x.returned else []), *x.lines]) if isinstance(x, ScriptRun) else x.text, f"{x.match.value}; {x.file}, line {x.line}"] for ref, x in refs.logs]
        out.append(Section("Server log", notes, Table(["Ref.", "Time", "Entry", "End", "Excerpt", "Why it belongs to this run"], rows, [7, 18, 34, 22, 70, 34]) if rows else None))
    if run.ui:
        bad = [f"{p.target.label}: {p.problem}" for p in run.ui.pages if p.state != UiPageState.OK]
        out.append(Section("Screenshots", [f"{run.ui.browser}, signed in as {run.ui.user or 'an unknown user'}.", *bad, *(f"Request stopped before it was sent: {x}" for x in run.ui.stopped_requests)],
                           pictures=[Picture(d.shots / s.file, f"{ref}: {s.caption} ({_when(s.taken_at)})") for ref, _p, s in refs.shots]))
    if rec.endpoints:
        out.append(Section("Server endpoints used", ["Addresses and answers only, without contents. {id} stands for a Work Item."], Table(
            ["Through", "Method", "Endpoint", "Answer", "Times"], [[u.provider, u.method, u.endpoint, u.status or "no answer", u.count] for u in rec.endpoints], [12, 12, 90, 14, 10])))
    if d.objects:
        out.append(Section("Work Items created in Polarion", [], Table(["Work Item", "Title", "Created", "Deleted"],
                                                                      [[a.ref, a.title, _when(a.created_at), _when(a.deleted_at) if a.deleted_at else "STILL THERE"] for a in d.objects], [16, 60, 24, 24])))
    if rec.inspection_gaps:
        out.append(Section("Could not be inspected", list(rec.inspection_gaps)))
    out.append(Section("Approvals", [], Table(["By", "At", "What was approved"], [[a.by, _when(a.at), a.what] for a in run.approvals], [16, 22, 110])))
    out.append(Section("Steps", [], Table(["Agent", "Step", "State", "Started", "Finished", "Outcome"],
                                          [[s.agent, s.title, s.status.value, _when(s.started_at), _when(s.finished_at), s.detail] for s in run.steps], [24, 40, 12, 22, 22, 60])))
    said = [m for m in d.messages if m.status != "replaced" and m.type not in ROUTINE]
    if said:
        out.append(Section("Messages between the agents", ["What the agents told each other or asked for. The complete list, with the start and end of every task, is in the JSON report."], Table(
            ["Time", "From", "To", "Type", "Message", "Evidence"], [[_when(m.at), m.sender, m.receiver, m.type.value, m.content, ", ".join(m.evidence)] for m in said], [18, 22, 22, 24, 70, 24])))
    advice = [*([f"Summary: {run.ai_summary}"] if run.ai_summary else [])]
    for x in run.defects or []:
        if x.advice:
            advice.append(" ".join([f"{x.id} {x.title}: {x.advice.explanation}", *(["Possible causes: " + "; ".join(x.advice.causes) + "."] if x.advice.causes else []),
                                    *(["Steps: " + "; ".join(x.advice.steps) + "."] if x.advice.steps else [])]))
    advice += [f"{i.requirement_label}: {i.understanding}" for i in run.insights if i.understanding]
    advice += [f"Question about the plan, {x.requirement_label}: {x.text}" for x in (run.plan_review.questions if run.plan_review else [])]
    if advice:
        out.append(Section("AI notes", [ADVICE, *advice], advice=True))
    return out


def head(d: ReportData) -> list[tuple[str, str]]:
    ai = f"{d.run.provider_name}, {d.run.model}: {d.usage.calls} request(s), {d.usage.input_tokens:,} tokens in, {d.usage.output_tokens:,} out" + (f", cost {d.usage.cost_text}" if d.usage.cost_text else "") if d.run.provider_id else "not used"
    if len(set(d.models.values())) > 1:
        ai += ". By agent: " + "; ".join(f"{a}: {m}" for a, m in d.models.items())
    return [("Execution", d.run.id), ("Task", d.run.task), ("Mode", "read-only" if d.run.mode.value == "inspect" else "controlled tests on temporary Work Items"), *_header(d.record)[1:], ("AI", ai)]


# ---------------------------------------------------------------- writers
def _clean(x: Any) -> str:
    return _CONTROL.sub("", scrub(str(x)) or "")


def write_json(d: ReportData, path: Path) -> None:
    run, refs, log = d.run, _Refs(d), d.run.evidence
    plain = lambda m, **kw: m.model_dump(mode="json", **kw)  # noqa: E731
    results = [{**plain(r), "references": refs.of(r)} for r in d.record.results]
    data = {
        "format": "pavs-agent-run", "format_version": 1, "application": f"{APP_NAME} {__version__}", "written_at": utcnow().isoformat(),
        "execution": {"id": run.id, "task": run.task, "mode": run.mode.value, "state": run.status.value, "verdict": d.record.verdict, "counts": d.record.counts(), "created_by": run.created_by,
                      "created_at": run.created_at.isoformat(), "started_at": plain(d.record)["started_at"], "finished_at": plain(d.record)["finished_at"]},
        "polarion": {"environment": d.record.environment_name, "server": d.record.server_url, "project": d.record.project_id, "version": d.record.release, "adapter": d.record.adapter, "accounts": d.record.accounts},
        "ai": {"used": bool(run.provider_id), "provider": run.provider_name, "model": run.model, "by_agent": d.models, **plain(d.usage)},
        "requirements": [{"id": r.id, "label": r.label, "text": r.text, "acceptance_criteria": r.acceptance_criteria, "source": r.source} for r in d.requirements],
        "test_cases": [plain(c) for c in d.cases], "results": results, "attempts": [{"reference": ref, **plain(a)} for ref, a in refs.attempts],
        "defects": None if run.defects is None else [plain(x, exclude={"advice"}) for x in run.defects],
        "not_tested": [{"requirement": a, "what": b, "why": c} for a, b, c in untested(d)],
        "evidence": {"missing": log.gaps if log else [], "log": plain(log.log, exclude={"scripts", "errors"}) if log else None,
                     "log_entries": [{"reference": ref, "kind": "script" if isinstance(x, ScriptRun) else "error", **plain(x)} for ref, x in refs.logs],
                     "screenshots": [{"reference": ref, "page": p.target.label, **plain(s)} for ref, p, s in refs.shots]},
        "requirement_evidence": traced(d, refs), "plan_review": plain(run.plan_review, exclude={"questions"}) if run.plan_review else None, "review": plain(run.review) if run.review else None,
        "strategy": plain(run.strategy) if run.strategy else None, "second_readings": [plain(x) for x in run.second], "api_not_asked": run.api.notes if run.api else [],
        "messages": [plain(m, exclude={"run_id"}) for m in d.messages], "context": [plain(c, exclude={"run_id"}) for c in d.context],
        "endpoints": [plain(u) for u in d.record.endpoints],
        "polarion_objects": [plain(a, include={"ref", "title", "created_at", "deleted_at"}) for a in d.objects], "not_inspected": d.record.inspection_gaps,
        "approvals": [plain(a) for a in run.approvals], "steps": [plain(s) for s in run.steps],
        "activity": [plain(e, include={"at", "kind", "agent", "message"}) for e in d.events if e.kind != EventKind.AI],
        "ai_advice": {"note": ADVICE, "summary": run.ai_summary, "defects": {x.id: plain(x.advice) for x in run.defects or [] if x.advice}, "requirements": [plain(i) for i in run.insights],
                      "plan_questions": [plain(x) for x in (run.plan_review.questions if run.plan_review else [])],
                      "manual_scenarios": [plain(m) for m in run.manual], "activity": [plain(e, include={"at", "agent", "message"}) for e in d.events if e.kind == EventKind.AI]}}
    path.write_text(json.dumps(scrubbed(data), ensure_ascii=False, indent=2), encoding="utf-8")


def scrubbed(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: scrubbed(v) for k, v in x.items()}
    if isinstance(x, list):
        return [scrubbed(v) for v in x]
    return _clean(x) if isinstance(x, str) else x


def write_html(d: ReportData, path: Path) -> None:
    e = lambda s: html.escape(_clean(s)).replace("\n", "<br>")  # noqa: E731
    parts = []
    for s in compose(d):
        body = "".join(f"<p>{e(n)}</p>" for n in s.notes[:1]) + ("<ul>" + "".join(f"<li>{e(n)}</li>" for n in s.notes[1:]) + "</ul>" if s.notes[1:] else "")
        if s.table:
            t = s.table
            body += "<div class='wide'><table><tr>" + "".join(f"<th>{e(h)}</th>" for h in t.head) + "</tr>"
            for row in t.rows:
                cells = "".join(f"<td><b>{e(STATUS_LABEL[v])}</b></td>" if i == t.status else f"<td>{e(v)}</td>" for i, v in enumerate(row))
                body += (f"<tr style='background:#{STATUS_COLOR[row[t.status]]}55'>" if t.status is not None else "<tr>") + cells + "</tr>"
            body += "</table></div>"
        for p in s.pictures:
            try:
                body += f"<figure><figcaption>{e(p.caption)}</figcaption><img alt='{html.escape(_clean(p.caption), quote=True)}' src='data:image/png;base64,{base64.b64encode(p.file.read_bytes()).decode()}'></figure>"
            except OSError:
                body += f"<p>{e(p.caption)}: this screenshot is no longer on this computer.</p>"
        parts.append(f"<section{' class=advice' if s.advice else ''}><h2>{e(s.title)}</h2>{body}</section>")
    rows = "".join(f"<tr><th>{e(k)}</th><td>{e(v)}</td></tr>" for k, v in head(d))
    path.write_text(f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Test report - {e(d.record.project_id)}</title>
<style>body{{font:14px Segoe UI,Arial,sans-serif;margin:24px;color:#1d2433}}h1{{margin-bottom:4px}}h2{{margin-top:32px}}.wide{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}
th,td{{border:1px solid #dde2ec;padding:6px 8px;text-align:left;vertical-align:top;overflow-wrap:anywhere;min-width:52px}}th{{background:#eef1f7}}.head th{{width:260px}}
figure{{margin:16px 0}}img{{max-width:100%;border:1px solid #dde2ec}}.advice{{border-left:4px solid #6d3fc0;padding-left:14px}}.advice h2{{color:#6d3fc0}}</style></head><body>
<h1>{e(APP_NAME)}: test report</h1><p>Project <b>{e(d.record.project_id)}</b> on {e(d.record.server_url)}</p><table class="head">{rows}</table>{''.join(parts)}
<p style="color:#6b7487">Generated by {e(APP_NAME)} {e(__version__)}. Every result comes from an executed check.</p></body></html>""", encoding="utf-8")


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + " ... (shortened; the HTML and JSON reports hold the full text)"


def write_pdf(d: ReportData, path: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import CondPageBreak, Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table as PdfTable, TableStyle

    styles = getSampleStyleSheet()
    small = styles["BodyText"].clone("small", fontSize=6.5, leading=8, splitLongWords=1)
    white = small.clone("white", textColor=colors.white)
    normal = styles["BodyText"].clone("normal", fontSize=8.5, leading=11)

    class Text(Paragraph):
        """Laid out once for each width. A table asks three times (its height, the page, the drawing), and that is most of the time a long report takes."""
        _laid_out = None

        def wrap(self, availWidth, availHeight):
            if self._laid_out is None or self._laid_out[0] != availWidth:
                self._laid_out = availWidth, super().wrap(availWidth, availHeight)
            return self._laid_out[1]
    p = lambda x, st: Text(html.escape(_cut(_clean(x), PDF_CELL)).replace("\n", "<br/>"), st)  # noqa: E731
    page = landscape(A4)[1] - 24 * mm                                # height between the margins

    class RowTable(PdfTable):
        """Breaks between rows. Only a row that is higher than a page continues on the next one."""

        def split(self, availWidth, availHeight):
            self.splitInRow = 0
            parts = super().split(availWidth, availHeight)
            if not parts and availHeight > page * 0.9:
                self.splitInRow = 1
                parts = super().split(availWidth, availHeight)
            return parts
    line, width = ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#dde2ec")), 273 * mm

    def table(rows, widths, extra, repeat=0):
        t = RowTable(rows, colWidths=[width * w / sum(widths) for w in widths], repeatRows=repeat)
        t.setStyle(TableStyle([line, ("VALIGN", (0, 0), (-1, -1), "TOP"), *extra]))
        return t
    story = [Paragraph(html.escape(f"{APP_NAME}: test report"), styles["Title"]),
             table([[p(k, normal), p(v, normal)] for k, v in head(d)], [60, 213], [("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eef1f7"))])]
    for s in compose(d):
        story += [CondPageBreak(45 * mm), Spacer(1, 5 * mm), Paragraph(html.escape(s.title), styles["Heading2"]), *(p(n, normal) for n in s.notes)]
        if s.table:
            t = s.table
            fill = [("BACKGROUND", (0, i), (-1, i), colors.HexColor(f"#{STATUS_COLOR[r[t.status]]}")) for i, r in enumerate(t.rows, 1)] if t.status is not None else []
            story += [Spacer(1, 2 * mm), table([[p(h, white) for h in t.head], *([p(STATUS_LABEL[v] if i == t.status else v, small) for i, v in enumerate(r)] for r in t.rows)], t.widths,
                                               [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#14213d")), *fill], 1)]
        for pic in s.pictures:
            try:
                w, h = ImageReader(str(pic.file)).getSize()
            except OSError:
                story.append(p(f"{pic.caption}: this screenshot is no longer on this computer.", normal))
                continue
            k = min(width / w, 150 * mm / h)
            story.append(KeepTogether([Spacer(1, 3 * mm), p(pic.caption, normal), Image(str(pic.file), w * k, h * k)]))
    story += [Spacer(1, 4 * mm), p(f"Generated by {APP_NAME} {__version__}. Every result comes from an executed check.", small)]
    SimpleDocTemplate(str(path), pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm, bottomMargin=12 * mm, title=f"{APP_NAME} test report", author=APP_NAME).build(story)


def write_xlsx(d: ReportData, path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws, bold, wrap = wb.active, Font(bold=True), Alignment(wrap_text=True, vertical="top")
    ws.title = "Summary"
    cell = lambda v: v if isinstance(v, int) else _cut(_s(_clean(v)), XLSX_CELL)  # noqa: E731
    sections = compose(d)
    rows = head(d) + [("Summary" if i == 0 else "", n) for i, n in enumerate(sections[0].notes)]
    for s in sections[1:]:
        if s.table is None and not s.pictures:
            rows += [(s.title if i == 0 else "", n) for i, n in enumerate(s.notes)]
    for i, (k, v) in enumerate(rows, 1):
        ws.cell(i, 1, k).font = bold
        ws.cell(i, 2, cell(v)).alignment = wrap
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 34, 120
    for s in sections[1:]:
        if s.table is None and not s.pictures:
            continue
        sheet = wb.create_sheet(s.title[:31])
        if s.table:
            t, extra = s.table, [d.record.project_id, d.record.release or "unknown"] if s.title == "Results" else []        # so that a filtered list still says where it was tested
            sheet.append(t.head + (["Project", "Polarion version"] if extra else []))
            for c in sheet[1]:
                c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="14213D")
            for r in t.rows:
                sheet.append([cell(STATUS_LABEL[v] if i == t.status else v) for i, v in enumerate(r)] + [cell(x) for x in extra])
                for c in sheet[sheet.max_row]:
                    c.alignment = wrap
                if t.status is not None:
                    sheet.cell(sheet.max_row, t.status + 1).fill = PatternFill("solid", fgColor=STATUS_COLOR[r[t.status]])
            for i, w in enumerate(t.widths + [16] * len(extra), 1):
                sheet.column_dimensions[get_column_letter(i)].width = max(w * 1.2, 10)
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
            for n in s.notes:
                ws.append([s.title, cell(n)])
                ws.cell(ws.max_row, 2).alignment = wrap
            continue
        row = 1
        for n in s.notes:
            sheet.cell(row, 1, cell(n))
            row += 1
        for pic in s.pictures:
            sheet.cell(row, 1, cell(pic.caption)).font = bold
            row += 1
            try:
                img = Image(str(pic.file))
            except OSError:
                sheet.cell(row, 1, "This screenshot is no longer on this computer.")
                row += 2
                continue
            k = min(1.0, 1000 / img.width)
            img.width, img.height = int(img.width * k), int(img.height * k)
            sheet.add_image(img, f"A{row}")
            row += int(img.height / 20) + 2
    wb.save(path)


WRITERS = {"html": write_html, "pdf": write_pdf, "xlsx": write_xlsx, "json": write_json}


def write_report(d: ReportData, path: str | Path) -> Path:
    path = Path(path)
    fmt = path.suffix.lower().lstrip(".")
    if fmt not in WRITERS:
        raise ValueError(f"Unsupported report format '{fmt}'. Use: {', '.join(WRITERS)}")
    WRITERS[fmt](d, path)
    return path

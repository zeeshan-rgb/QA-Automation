"""Stage 5: server logs, evidence, defects and the run report. Logs are invented, the server is a mock, the model a fake."""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from html import escape

import httpx
import pytest

from tests.test_agents import FakeModel, provider
from tests.test_workflow_agent import FINISH, PROJECT, REVIEW, SKIP, cond, plan, run_all, workflow, world  # noqa: F401
from pavs.domain.agents import EventKind, ExecutionMode, RunStatus
from pavs.domain.enums import TestStatus as S
from pavs.domain.errors import ConfigurationError, ServerExcluded
from pavs.domain.evidence import Basis, DefectKind, Match, ScriptState
from pavs.domain.testing import CheckResult, TestRunRecord
from pavs.engines.agents.defects import explain_request
from pavs.engines.agents.evidence import collect
from pavs.engines.analysis.server_logs import executions, folder_of_repository, parse, read_folder

LOG = "com.polarion.scripting.workflow.ScriptFileLogger"
OLD = datetime(2020, 1, 1, tzinfo=timezone.utc)


def line(at, text, thread="exec-1", cid="AAA1", user="admin", item="", level="INFO", source=LOG):
    ctx = " | ".join([thread, *([f"cID:{cid}"] if cid else []), *([f"u:{user}"] if user else []), *([f"i:{item}"] if item else [])])
    return f"{at:%Y-%m-%d %H:%M:%S},{at.microsecond // 1000:03} [{ctx}] {level:<5} {source} - {text}"


def script(at, name="acme/check.js", out=(), returned="null", status="OK", end=True, **kw):
    rows = [f"Starting execution of [{name}]", *(["Script output:", *out] if out else []), f"Evaluation of [{name}] returned < {returned} >"]
    return [line(at, t, **kw) for t in rows + ([f"Execution of [{name}] has ended after 12 ms. with status {status}"] if end else [])]


def write(folder, rows, name="log4j-scripts-20260101-0800-00.log"):
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / name).open("a", encoding="utf-8") as f:
        f.write("\n".join(rows) + "\n")
    return folder


# ---------------------------------------------------------------- reading a log
AT = datetime(2026, 1, 31, 18, 49, 8, 21000)


def test_a_script_execution_is_read_with_its_end():
    x, = executions(parse(script(AT, out=["Checking AD-7", "done"], returned="Please link a test first.", item="acme/AD-7"), "f.log"))
    assert (x.script, x.status, x.duration_ms, x.returned, x.lines, x.errors) == ("acme/check.js", "OK", 12, "Please link a test first.", ["Checking AD-7", "done"], [])
    assert (x.first.at, x.first.user, x.first.request, x.first.item, x.first.line) == (AT, "admin", "AAA1", "acme/AD-7", 1)


def test_words_inside_the_output_are_not_taken_for_the_end():
    rows = script(AT, out=["Item saved with status [approved]", "Execution of [other.js] has ended after 1 ms. with status OK", "0 errors found"], end=False)
    x, = executions(parse(rows))
    assert x.status == "" and len(x.lines) == 3 and not x.errors


def test_nested_threads_and_line_breaks():
    rows = [line(AT, "Starting execution of [outer.js]"), line(AT, "Script output:"), line(AT, "one"), *script(AT, "inner.js", out=["two"]),
            line(AT, "Starting execution of [other.js]", thread="exec-2", cid="BBB1"), line(AT, "three"), "    second line", line(AT, "Execution of [outer.js] has ended after 5 ms. with status WITH_WARNING")]
    got = {x.script: x for x in executions(parse(rows))}
    assert got["outer.js"].lines == ["one", "three\n    second line"] and got["outer.js"].status == "WITH_WARNING"
    assert got["inner.js"].lines == ["two"] and got["inner.js"].status == "OK" and got["other.js"].status == ""


def test_a_thread_that_serves_a_new_request_closes_the_old_script():
    a, b = executions(parse([line(AT, "Starting execution of [a.js]"), *script(AT, "b.js", cid="AAA2", out=["mine"])]))
    assert a.status == "" and not a.lines and b.lines == ["mine"]


def test_only_log_files_of_the_time_are_read(tmp_path):
    f = write(tmp_path / "main", script(AT))
    write(f, script(AT, "rolled.js"), "log4j-scripts-20260101-0800-00.log.2026-05")
    write(f, script(AT, "old.js"), "log4j-scripts-20250101-0800-00.log")
    os.utime(f / "log4j-scripts-20250101-0800-00.log", (1, 1))
    write(f, ["password=abc"], "log4j-security-20260101.log")
    write(f, [line(AT, "boom", level="ERROR", source="com.acme.X"), "\tat com.acme.X.run(X.java:1)", line(AT, "careful", level="WARN")], "log4j-errors-20260101-0800-00.log")
    got = read_folder(f, OLD)
    assert {x.script for x in got.executions} == {"acme/check.js", "rolled.js"} and [e.text for e in got.errors] == ["boom\n\tat com.acme.X.run(X.java:1)"]
    with pytest.raises(ConfigurationError, match="does not exist"):
        read_folder(tmp_path / "nowhere", OLD)


def test_a_very_large_file_is_read_from_the_end_and_that_is_said(tmp_path, monkeypatch):
    monkeypatch.setattr("pavs.engines.analysis.server_logs.MAX_READ", 2_000)
    f = write(tmp_path / "main", [x for i in range(50) for x in script(AT, f"s{i}.js")])
    got = read_folder(f, OLD)
    assert got.cut == ["log4j-scripts-20260101-0800-00.log"] and got.executions[-1].script == "s49.js" and len(got.executions) < 10


def test_the_default_folder_next_to_the_repository(tmp_path):
    repo = tmp_path / "data" / "svn" / "repo"
    repo.mkdir(parents=True)
    assert folder_of_repository(repo) is None and folder_of_repository(tmp_path) is None
    (tmp_path / "data" / "logs" / "main").mkdir(parents=True)
    assert folder_of_repository(repo) == tmp_path / "data" / "logs" / "main"


# ---------------------------------------------------------------- what belongs to the run
def record(**kw):
    t = datetime(2026, 1, 31, 12, 0, 0, tzinfo=timezone.utc)
    a = CheckResult(check_id="W-1", group="Workflow tests", name="try", status=S.PASS, started_at=t, finished_at=t + timedelta(seconds=3), objects=["AD-7"])
    return TestRunRecord(**(dict(environment_id="e", project_id="acme", started_at=t - timedelta(minutes=1), finished_at=t + timedelta(minutes=1), attempts=[a], accounts=["admin"]) | kw)), t


def reading(tmp_path, rec, rows, same_computer=False):
    f = write(tmp_path / "main", rows)
    return collect(rec, [], None, read_folder(f, OLD), folder=str(f), chosen=True, same_computer=same_computer)


def test_entries_are_matched_by_item_request_and_account(tmp_path):
    rec, t = record()
    t = t.replace(tzinfo=None) + timedelta(hours=5, minutes=30, seconds=1)           # the server is in another time zone
    rows = [*script(t, "named.js", out=["Item AD-7"], cid="R1"), *script(t, "same.js", cid="R1"), *script(t, "time.js", cid="R2"),
            *script(t, "somebody.js", cid="R3", user="lee", out=["Item AD-70"]), *script(t + timedelta(seconds=30), "between.js", cid="R4"), *script(t + timedelta(hours=2), "later.js", cid="R5")]
    log = reading(tmp_path, rec, rows).log
    assert {s.script: (s.match, s.tests) for s in log.scripts} == {
        "named.js": (Match.NAMED, ["W-1"]), "same.js": (Match.REQUEST, ["W-1"]), "time.js": (Match.TIME, ["W-1"]), "between.js": (Match.TIME, [])}
    assert "UTC+05:30" in log.clock and log.unrelated == 1
    assert log.scripts[0].at.astimezone(timezone.utc) == datetime(2026, 1, 31, 12, 0, 1, tzinfo=timezone.utc)


def test_without_a_known_clock_only_named_entries_count(tmp_path):
    rec, t = record()
    log = reading(tmp_path, rec, script(t.replace(tzinfo=None), "time.js")).log
    assert not log.scripts and "not known" in log.clock


def test_an_old_item_with_the_same_id_does_not_come_from_this_run(tmp_path):
    rec, t = record()
    log = reading(tmp_path, rec, script(t.replace(tzinfo=None) - timedelta(days=30, minutes=7), "old.js", out=["Item AD-7"])).log
    assert not log.scripts


@pytest.mark.parametrize("out,returned,status,state,problem", [
    (["all fine"], "null", "OK", ScriptState.ENDED, ""), (["[ERROR] no field 'x'"], "null", "OK", ScriptState.ERRORS, "printed an error"), (["0 errors"], "true", "OK", ScriptState.ENDED, ""),
    (["TypeError: x is null"], "null", "WITH_WARNING", ScriptState.NOT_OK, "status WITH_WARNING"), (["[ERROR] Link a test first."], "Link a test first.", "OK", ScriptState.ERRORS, "")])
def test_the_end_status_is_not_believed_alone(tmp_path, out, returned, status, state, problem):
    rec, t = record()
    s, = reading(tmp_path, rec, script(t.astimezone().replace(tzinfo=None), out=[*out, "AD-7"], returned=returned, status=status), same_computer=True).log.scripts
    assert s.state == state and (problem in s.problem if problem else not s.problem)


def test_log_excerpts_are_redacted(tmp_path):
    rec, t = record()
    s, = reading(tmp_path, rec, script(t.astimezone().replace(tzinfo=None), out=["AD-7 token=abcdef123456"]), same_computer=True).log.scripts
    assert "abcdef123456" not in " ".join(s.lines)


def test_a_flood_of_entries_is_limited_and_that_is_said(tmp_path, monkeypatch):
    monkeypatch.setattr("pavs.engines.agents.evidence.KEEP", 3)
    rec, t = record()
    e = reading(tmp_path, rec, [x for i in range(5) for x in script(t.astimezone().replace(tzinfo=None), f"s{i}.js", out=["AD-7"])], same_computer=True)
    assert len(e.log.scripts) == 3 and e.log.left_out == 2 and any("2 further log entries" in g for g in e.gaps)


def test_unread_logs_are_missing_evidence_not_a_failure():
    rec, _ = record()
    e = collect(rec, [], None, None)
    assert "no log folder is known" in e.log.problem and any("not read" in g for g in e.gaps)


# ---------------------------------------------------------------- a whole run with a server that writes a script log
SCRIPTED = workflow(cond("PolarionScriptCondition", script="gate.js"), functions='<function name="PolarionScriptFunction"><param name="script" value="stamp.js"/></function>')


@pytest.fixture
def logged(world, tmp_path, monkeypatch):  # noqa: F811
    """The mock server writes a log like Polarion does whenever an action is run."""
    def make(wf=SCRIPTED, refuse="", stamp=(), **kw):
        ctx, app, env = world(wf, **kw)
        logs = tmp_path / "server" / "data" / "logs" / "main"
        logs.mkdir(parents=True)
        real, n = app.store.patch, [0]

        def patch(project, ref, body, query, user):
            if not query.get("workflowAction"):
                return real(project, ref, body, query, user)
            n[0] += 1
            kw = dict(cid=f"C{n[0]}", item=f"{project}/{ref}")
            write(logs, script(datetime.now(), f"{project}/gate.js", returned=refuse or "null", **kw))
            if refuse:
                return 400, {"errors": [{"status": "400", "title": "Bad Request", "detail": "The action is not available."}]}
            out = real(project, ref, body, query, user)
            write(logs, script(datetime.now(), f"{project}/stamp.js", out=stamp, **kw))
            return out
        monkeypatch.setattr(app.store, "patch", patch)
        monkeypatch.setattr(app.store, "unmet", lambda *a: "")          # the script condition says yes
        return ctx, app, env, logs
    return make


def here(ctx, env, logs, monkeypatch):
    """As if this Polarion ran on this computer."""
    monkeypatch.setattr("pavs.services.agents.is_local_host", lambda url: True)
    monkeypatch.setattr("pavs.services.agents.find_local_repository", lambda: str(logs.parent.parent / "svn" / "repo"))


def test_the_logs_of_a_local_server_are_read_after_the_run(logged, monkeypatch):
    ctx, app, env, logs = logged()
    here(ctx, env, logs, monkeypatch)
    run = plan(ctx, env, FINISH)
    assert str(logs) in dict(ctx.agents.approval_text(run, {c.id for c in ctx.agents.plan(run).cases}, False))["Server logs"]
    run = run_all(ctx, run)
    s = run.scenarios[-1]
    assert run.status == RunStatus.COMPLETED and [(x.script, x.state, x.match, x.tests) for x in run.evidence.log.scripts] == [
        (f"{PROJECT}/gate.js", ScriptState.ENDED, Match.NAMED, [s.id]), (f"{PROJECT}/stamp.js", ScriptState.ENDED, Match.NAMED, [s.id])]
    assert not run.evidence.gaps and run.defects == [] and run.step("defects").detail == "nothing failed"
    a = ctx.agents.record(run).attempts[0]
    assert a.objects and any(c.method == "PATCH" and a.objects[0] in c.endpoint and c.status == 204 for c in a.calls)
    assert any(u.method == "POST" and u.endpoint.endswith("/workitems") for u in ctx.agents.record(run).endpoints)
    assert not any(a.objects[0] in u.endpoint for u in ctx.agents.record(run).endpoints)


def test_a_script_missing_in_the_log_is_named(logged, monkeypatch):
    ctx, app, env, logs = logged()
    here(ctx, env, logs, monkeypatch)
    run = run_all(ctx, plan(ctx, env, FINISH))
    p = next(logs.iterdir())
    p.write_text("\n".join(x for x in p.read_text("utf-8").split("\n") if "stamp.js" not in x), "utf-8")
    run = ctx.agents.read_logs(run.id)
    assert any("holds no execution of PolarionScriptFunction (stamp.js)" in g for g in run.evidence.gaps) and not any("gate.js" in g for g in run.evidence.gaps)
    assert run.verdict == ctx.agents.record(run).verdict and run.status == RunStatus.COMPLETED


def test_a_script_that_prints_an_error_is_a_defect_although_the_test_passed(logged, monkeypatch):
    ctx, app, env, logs = logged(stamp=["[ERROR] field 'stamp' does not exist"])
    here(ctx, env, logs, monkeypatch)
    run = run_all(ctx, plan(ctx, env, FINISH))
    d, = run.defects
    assert ctx.agents.record(run).counts()["fail"] == 0 and run.verdict != "FAILED"
    assert d.kind == DefectKind.SCRIPT and "stamp.js" in d.title and d.from_log and d.requirements == ["REQ-3"] and d.basis == Basis.LIKELY


def test_the_reason_a_script_gave_explains_the_refusal(logged, monkeypatch):
    ctx, app, env, logs = logged(wf="", refuse="Assign a trained reviewer first.")
    here(ctx, env, logs, monkeypatch)
    run = run_all(ctx, plan(ctx, env, REVIEW))
    a = next(a for a in ctx.agents.record(run).attempts if a.check_id == run.scenarios[-1].id)
    assert a.status == S.FAIL
    d = next(d for d in run.defects if d.from_log)
    assert "Assign a trained reviewer first." in d.cause and d.basis == Basis.LIKELY
    refused = [x for x in run.evidence.log.scripts if x.refusal]
    assert refused and not any(x.problem for x in refused)


def test_logs_of_another_server_come_from_a_folder_a_person_chose(logged, tmp_path):
    ctx, app, env, logs = logged()
    run = run_all(ctx, plan(ctx, env, FINISH))
    assert "no log folder is known" in run.evidence.log.problem and not run.evidence.log.scripts
    assert "Server logs" not in dict(ctx.agents.approval_text(run, set(), False))
    before = run.model_dump_json(exclude={"updated_at"})
    with pytest.raises(ConfigurationError, match="does not exist"):
        ctx.agents.read_logs(run.id, str(tmp_path / "nowhere"))
    assert ctx.agents.get(run.id).model_dump_json(exclude={"updated_at"}) == before
    run = ctx.agents.read_logs(run.id, str(logs))
    assert len(run.evidence.log.scripts) == 2 and run.evidence.log.chosen_by_person and "UTC" in run.evidence.log.clock
    assert ctx.agents.get(run.id).log_folder == str(logs)


def test_an_excluded_server_and_an_unfinished_run_are_refused(logged):
    ctx, app, env, logs = logged()
    run = plan(ctx, env, FINISH)
    with pytest.raises(ConfigurationError, match="finished"):
        ctx.agents.read_logs(run.id, str(logs))
    run = run_all(ctx, run)
    ctx.access.set_excluded(["mock.test"])
    with pytest.raises(ServerExcluded):
        ctx.agents.read_logs(run.id, str(logs))


def test_a_run_of_an_earlier_version_can_be_analysed(logged):
    ctx, app, env, logs = logged()
    run = run_all(ctx, plan(ctx, env, FINISH))
    run.steps, run.evidence, run.defects = [s for s in run.steps if s.key not in ("evidence", "defects")], None, None
    ctx.agents.repo.save(run)
    run = ctx.agents.read_logs(run.id, str(logs))
    assert run.step("defects").status.value == "done" and run.defects == []


def test_a_broken_log_folder_never_fails_the_run(logged, monkeypatch):
    ctx, app, env, logs = logged()
    here(ctx, env, logs, monkeypatch)
    monkeypatch.setattr("pavs.services.agents.read_folder", lambda *a: (_ for _ in ()).throw(ConfigurationError("The log folder cannot be read: denied")))
    run = run_all(ctx, plan(ctx, env, FINISH))
    assert run.status == RunStatus.COMPLETED and "denied" in run.evidence.log.problem


# ---------------------------------------------------------------- defects
def defects(ctx, env, text, **kw):
    run = run_all(ctx, plan(ctx, env, text, **kw))
    failed = {r.check_id for r in ctx.agents.record(run).results if r.status in (S.FAIL, S.ERROR)}
    assert failed == {i for d in run.defects for i in d.results}                # every failure is in a defect, and nothing else is
    assert sum(len(d.results) for d in run.defects) == len(failed)
    return run, run.defects


READ = ExecutionMode.INSPECT


def test_checks_that_fail_for_the_same_reason_share_a_defect(world):  # noqa: F811
    ctx, _, env = world()
    run, ds = defects(ctx, env, "REQ-1: The role auditor must exist.\nREQ-2: The role auditor cannot delete Work Items.\n", mode=READ)
    d, = ds
    assert (d.kind, d.basis, d.requirements) == (DefectKind.MISSING, Basis.PROVEN, ["REQ-1", "REQ-2"]) and "no role 'auditor'" in d.title


def test_a_forbidden_way_names_the_workflow_file_and_what_else_uses_it(world):  # noqa: F811
    ctx, _, env = world()
    run, ds = defects(ctx, env, "REQ-6: Requirement work items cannot move from Reviewed to Draft.\nREQ-7: Requirement work items can move from Reviewed to Approved.\n", mode=READ)
    d, = ds
    assert d.kind == DefectKind.WRONG and d.severity == "high" and any("workflow" in a and ".xml" in a for a in d.affected)
    assert any("REQ-7" in r for r in d.risks)


def test_a_rule_that_is_not_enforced(world):  # noqa: F811
    ctx, app, env = world()
    app.store.ignore_required.add("reviewer")
    run, ds = defects(ctx, env, REVIEW)
    d = next(d for d in ds if d.kind == DefectKind.NOT_ENFORCED)
    assert d.severity == "high" and d.basis == Basis.OPEN and "without the required field 'reviewer'" in d.title
    assert any(r.startswith("check again: REQ-1") for r in d.risks)


def test_a_defect_says_since_when(world, monkeypatch):  # noqa: F811
    ctx, app, env = world()
    assert defects(ctx, env, REVIEW)[1] == []
    app.store.ignore_required.add("reviewer")
    assert defects(ctx, env, REVIEW)[1][0].since


def test_health_problems_become_defects_and_nothing_is_changed(world):  # noqa: F811
    ctx, app, env = world()
    run = ctx.agents.approve(plan(ctx, env, REVIEW, READ).id, set(), include_health=True)
    run = ctx.agents.execute(run.id)
    failed = [r for r in ctx.agents.record(run).results if r.status == S.FAIL]
    assert len(run.defects) == len(failed) and all(d.suggestion for d in run.defects) and not app.store.writes


# ---------------------------------------------------------------- a model explains
def answer(body):
    refs = re.findall(r'"ref": "(D\d+)"', body["messages"][1]["content"])
    return FakeModel.reply(json.dumps({"summary": "One rule is missing. Everything passed.", "defects": [
        {"ref": r, "explanation": "Because.", "causes": ["a"], "steps": ["look"]} for r in [*refs, "D99"]]}))


def with_model(ctx, run, model):
    p = ctx.llm.save(provider(), "key-123456", consent=True)
    ctx.llm.transport = httpx.MockTransport(model)
    run.provider_id, run.provider_name, run.model = p.id, p.name, p.model
    ctx.agents.repo.save(run)


def test_a_model_explains_and_decides_nothing(logged, monkeypatch):
    ctx, app, env, logs = logged(stamp=["[ERROR] field 'secret-stamp' does not exist"])
    here(ctx, env, logs, monkeypatch)
    run = run_all(ctx, plan(ctx, env, FINISH + "REQ-1: The role auditor must exist.\n"))
    with pytest.raises(ConfigurationError, match="without an AI provider"):
        ctx.agents.explain(run.id)
    seen = []
    with_model(ctx, run, lambda q: (seen.append(q.content.decode()), answer(json.loads(q.content)))[1])
    kept = [d.model_dump(exclude={"advice"}) for d in run.defects]
    results = ctx.agents.record(run).model_dump_json()
    run = ctx.agents.explain(run.id)
    assert "secret-stamp" not in seen[-1] and [d.model_dump(exclude={"advice"}) for d in run.defects] == kept
    assert all(d.advice.explanation == "Because." for d in run.defects) and run.ai_summary.startswith("One rule")
    assert ctx.agents.record(run).model_dump_json() == results and run.verdict == "FAILED"
    ev = ctx.agents.events(run.id)
    assert ev[-1].kind == EventKind.AI and any("D99" in e.message for e in ev)
    ctx.agents.explain(run.id, with_logs=True)
    assert "secret-stamp" in seen[-1]
    ctx.agents.ask(run.id, "Why?")
    assert "secret-stamp" not in seen[-1] and "REQ-1" in seen[-1]


def test_defects_that_do_not_fit_are_counted(world):  # noqa: F811
    ctx, _, env = world()
    run, ds = defects(ctx, env, "REQ-1: The role auditor must exist.\nREQ-2: The role inspector must exist.\n", mode=READ)
    _req, asked, left = explain_request(["x"], ds * 200, {}, False, 4_000, 500)
    assert asked and len(asked) + left == 400


# ---------------------------------------------------------------- the report
def test_reports_hold_everything_and_no_secret(logged, monkeypatch, tmp_path):
    from openpyxl import load_workbook
    from pypdf import PdfReader
    ctx, app, env, logs = logged(stamp=["[ERROR] token=abcdef123456 =1+1", "\x07bell"])
    here(ctx, env, logs, monkeypatch)
    run = run_all(ctx, plan(ctx, env, FINISH + SKIP + "REQ-1: The role auditor must exist.\nREQ-9: The application must feel friendly.\n"))
    run.defects[0].advice = None
    run.ai_summary = "Advice of a model."
    ctx.agents.repo.save(run)
    out = {ext: ctx.agents.export(run.id, tmp_path / f"r.{ext}") for ext in ("html", "pdf", "xlsx", "json", "csv")}
    html = out["html"].read_text("utf-8")
    wb = load_workbook(out["xlsx"])
    xlsx = "\n".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row)
    pdf = "\n".join(p.extract_text() for p in PdfReader(out["pdf"]).pages)
    data = json.loads(out["json"].read_text("utf-8"))
    item = ctx.agents.record(run).attempts[0].objects[0]
    for text in (html, xlsx, pdf, json.dumps(data)):
        flat = re.sub(r"\s+", "", text)
        assert all(x in flat for x in ("REQ-3", "auditor", PROJECT, item, "stamp.js", "2606", run.id)), text[:200]
        assert "abcdef123456" not in text and "\x07" not in text
    assert "Written by an AI model" in html and html.index("Advice of a model.") > html.index("<h2>Results</h2>")
    assert data["ai_advice"]["summary"] == "Advice of a model." and "Advice of a model." not in json.dumps({k: v for k, v in data.items() if k != "ai_advice"})
    assert {r["status"] for r in data["results"]} >= {"fail"} and data["polarion"]["version"] and all(o["deleted_at"] for o in data["polarion_objects"])
    assert any(r["references"] for r in data["results"]) and data["attempts"][0]["calls"] and data["endpoints"]
    assert any(x["requirement"] == "REQ-9" for x in data["not_tested"])
    head = [c.value for c in wb["Results"][1]]
    assert head[-2:] == ["Project", "Polarion version"] and wb["Results"]["J2"].value == PROJECT
    assert data["defects"] and all(escape(d["title"]) in html for d in data["defects"])
    with pytest.raises(ValueError):
        ctx.agents.export(run.id, tmp_path / "r.docx")


def test_a_report_with_very_long_cells_and_screenshots(world, tmp_path):  # noqa: F811
    from PIL import Image

    from pavs.domain.browser import UiInspection, UiPage, UiPageState, UiShot, UiTarget, UiTargetKind
    from pavs.infra import paths
    ctx, _, env = world()
    run = run_all(ctx, plan(ctx, env, REVIEW, READ))
    rec = ctx.agents.record(run)
    rec.results[0].evidence = ["word " * 20_000, "x" * 40_000, "seen on REQ-55"]
    ctx.testing.runs.delete([rec.id])
    ctx.testing.runs.add(rec)
    shots = [UiShot(file="01.png", caption="REQ-55 top"), UiShot(file="02.png", caption="gone")]
    run.ui = UiInspection(browser="B", user="U", pages=[UiPage(target=UiTarget(kind=UiTargetKind.WORK_ITEM, ref="REQ-55"), state=UiPageState.OK, shots=shots)])
    ctx.agents.repo.save(run)
    folder = paths.evidence_dir(run.id)
    folder.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (1400, 3000), "white").save(folder / "01.png")
    for ext in ("html", "pdf", "xlsx", "json"):
        assert ctx.agents.export(run.id, tmp_path / f"r.{ext}").stat().st_size > 1_000
    html = (tmp_path / "r.html").read_text("utf-8")
    assert html.count("data:image/png;base64,") == 1 and "no longer on this computer" in html
    assert json.loads((tmp_path / "r.json").read_text("utf-8"))["results"][0]["references"] == ["S1", "S2"]


def test_a_report_needs_a_test_run(world, tmp_path):  # noqa: F811
    ctx, _, env = world()
    run = plan(ctx, env, REVIEW)
    with pytest.raises(ConfigurationError, match="no test run"):
        ctx.agents.export(run.id, tmp_path / "r.html")


# ---------------------------------------------------------------- the page
def test_page_shows_defects_and_evidence(logged, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from pavs.ui.pages.agents import AgentsPage
    app_ = QApplication.instance() or QApplication([])
    ctx, app, env, logs = logged(stamp=["[ERROR] <b>stamp</b> failed"])
    here(ctx, env, logs, monkeypatch)
    run = run_all(ctx, plan(ctx, env, FINISH + "REQ-1: The role auditor must exist.\n"))
    page = AgentsPage(ctx)
    app_.processEvents()
    assert page.run.id == run.id and page.defects.rowCount() == len(run.defects) == 2
    assert "auditor" in page.defect_text.toPlainText() or "stamp.js" in page.defect_text.toPlainText()
    page.defects.setCurrentCell(1, 0)
    assert run.defects[1].title in page.defect_text.toPlainText()
    seen = page.evidence.toPlainText()
    assert "stamp.js" in seen and "<b>stamp</b> failed" in seen and "gate.js" in seen
    assert page.btn_logs.isEnabled() and page.btn_export.isEnabled() and not page.btn_explain.isEnabled()
    assert all(page.agents.item(i, 1).text() == "Ready" for i in range(page.agents.rowCount()))
    page.deleteLater()

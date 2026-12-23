"""The 14 scenarios the multi-agent phase has to show (docs/MULTI-AGENT-PLAN.md, section 4), each through the whole application: service, orchestrator, agents, database, page, report.
Everything here runs against the mock server. A run on a real Polarion is described in docs/MULTI-AGENT-DELIVERY.md."""
import json
import sqlite3
import threading

import httpx
import pytest

from mock_polarion import PROFILES, MockPolarion
from pavs.app import build_context
from pavs.domain.agents import ExecutionMode, RunStatus, StepStatus as S
from pavs.domain.errors import ConfigurationError
from pavs.domain.review import Conclusion as C
from pavs.domain.tasks import MessageType as M
from pavs.engines.agents.catalog import API, CONFIGURATION, EXECUTION, REVIEWER, SCRIPTS, WORKFLOW
from pavs.engines.testing.api_checks import ApiTester
from pavs.infra.vault import MemoryBackend
from pavs.services.orchestrator import YOU

from tests.test_collaboration import full
from tests.test_review import NO_CRITICAL, NO_DELETE, SPARKLE, of
from tests.test_workflow_agent import PROJECT, REVIEW, SEED_IDS, SKIP, URL, nothing_left, plan, run_all, world  # noqa: F401

ALL = REVIEW + SKIP + NO_DELETE + SPARKLE + NO_CRITICAL


def restarted(ctx, app, path=None):
    """The program closed and started again: a new instance on the same database."""
    return build_context(db_path=path or ctx.db.path, vault_backend=MemoryBackend(), http_transport=httpx.WSGITransport(app=app), log_to_file=False)


def approve(ctx, run):
    return ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})


def test_01_independent_agents_work_at_the_same_moment(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    meet, a = threading.Barrier(2, timeout=20), ctx.agents              # each waits until the other one is there: one after another cannot pass
    monkeypatch.setattr(a, "_match", lambda *x, real=a._match: (meet.wait(), real(*x))[1])
    monkeypatch.setattr(a, "_scenarios", lambda *x, real=a._scenarios: (meet.wait(), real(*x))[1])
    run = plan(ctx, env, ALL)
    c, w = (next(x for x in a.attempts(run.id) if x.agent == n) for n in (CONFIGURATION, WORKFLOW))
    assert c.started_at < w.finished_at and w.started_at < c.finished_at and run.config_refs and run.scenarios
    assert a.watch(run.id).together()[0] == 2


def test_02_no_task_starts_before_what_it_needs_is_finished(world):  # noqa: F811
    ctx, app, env = world()
    run = full(ctx, env, ALL, mode=ExecutionMode.CONTROLLED)
    ends = {a.key: a.finished_at for a in ctx.agents.attempts(run.id)}
    pairs = [(a.key, n) for a in ctx.agents.attempts(run.id) for n in run.step(a.key).needs if n in ends]
    assert len(pairs) > 15 and all(ends[n] <= next(a.started_at for a in ctx.agents.attempts(run.id) if a.key == k) for k, n in pairs)
    assert run.status == RunStatus.COMPLETED and nothing_left(ctx, app, env)


def test_03_messages_are_structured_and_stored(world):  # noqa: F811
    ctx, _app, env = world()
    run = full(ctx, env, ALL)
    with sqlite3.connect(ctx.db.path) as other:                         # not through the program that wrote them
        rows = [(t, s, r, st, json.loads(d)) for t, s, r, st, d in other.execute("SELECT type, sender, receiver, status, data FROM agent_messages WHERE run_id=?", (run.id,))]
    other.close()
    assert {r[0] for r in rows} >= {"TASK_ASSIGNED", "TASK_STARTED", "TASK_COMPLETED", "TASK_REQUESTED", "FINDING_CREATED", "EVIDENCE_AVAILABLE", "REVIEW_REQUESTED", "REVIEW_COMPLETED", "APPROVAL_REQUIRED"}
    assert all(s and r and d["task"] is not None and d["at"] and {"content", "priority", "evidence", "data"} <= set(d) for _t, s, r, _st, d in rows)
    assert not any(st == "sent" for t, _s, r, st, _d in rows if t in ("REVIEW_REQUESTED", "EVIDENCE_AVAILABLE"))         # the receiver really took them


def test_04_an_agent_gets_work_done_by_another_one_only_through_the_orchestrator(world):  # noqa: F811
    ctx, _app, env = world()
    run = full(ctx, env, NO_CRITICAL, scripts=False)
    child = next(s for s in run.steps if s.asked_by)
    said = [(m.type, m.sender, m.receiver) for m in ctx.agents.messages(run.id) if m.task in ("doubts", child.key)]
    assert child.agent == API and run.step(child.asked_by).agent == REVIEWER
    assert (M.TASK_REQUESTED, REVIEWER, API) in said and (M.TASK_ASSIGNED, "Orchestrator", API) in said and [s.agrees for s in run.second] == [True]


def test_05_a_failure_stops_only_what_depends_on_it(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    monkeypatch.setattr(ctx.agents, "_scripts", lambda t: 1 / 0)
    run = ctx.agents.create(text=ALL, env_id=env.id, project_id=PROJECT, scripts=True)
    with pytest.raises(ZeroDivisionError):
        ctx.agents.prepare(run.id)
    run = ctx.agents.get(run.id)
    assert {s.key for s in run.steps if s.status == S.FAILED} == {"scripts"} and run.step("review-plan").status == S.DONE and run.scenarios and run.plan_review
    assert [x.state for x in ctx.agents.watch(run.id).agents() if x.agent == SCRIPTS] == ["failed"]


def test_06_a_failed_task_is_tried_again_alone_and_a_write_never(world, monkeypatch):  # noqa: F811
    ctx, app, env = world()
    a, real = ctx.agents, ctx.agents._scripts
    monkeypatch.setattr(a, "_scripts", lambda t: 1 / 0)
    run = a.create(text=REVIEW, env_id=env.id, project_id=PROJECT, scripts=True, mode=ExecutionMode.CONTROLLED)
    with pytest.raises(ZeroDivisionError):
        a.prepare(run.id)
    before = {s.key: (s.attempts, s.finished_at) for s in a.get(run.id).steps if s.status == S.DONE}
    monkeypatch.setattr(a, "_scripts", real)
    run = a.retry(run.id, "scripts")
    assert run.status == RunStatus.AWAITING_APPROVAL and run.step("scripts").attempts == 2 and run.scripts.results
    assert {k: (run.step(k).attempts, run.step(k).finished_at) for k in before} == before
    assert [(x.attempt, x.status) for x in a.attempts(run.id) if x.key == "scripts"] == [(1, "failed"), (2, "done")]
    approve(ctx, run)
    real_run = ctx.testing.run
    monkeypatch.setattr(ctx.testing, "run", lambda *x, **k: (real_run(*x, **k), 1 / 0)[1])      # it fails after it has written
    with pytest.raises(ZeroDivisionError):
        a.execute(run.id)
    writes = len(app.store.writes)
    assert writes and a.get(run.id).step("execute").status == S.FAILED
    monkeypatch.setattr(ctx.testing, "run", real_run)
    with pytest.raises(ConfigurationError, match="never repeated"):
        a.retry(run.id, "execute")
    assert len(app.store.writes) == writes and a.get(run.id).step("execute").attempts == 1


def test_07_pause_and_go_on_after_a_restart(world):  # noqa: F811
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    approve(ctx, run)
    run = ctx.agents.execute(run.id, progress=lambda m, p: ctx.agents.pause(run.id))
    assert run.status == RunStatus.PAUSED and run.step("defects").status == S.PENDING
    new = restarted(ctx, app)
    try:
        assert new.agents.state(new.agents.get(run.id)) == "paused"
        while run.status == RunStatus.PAUSED:
            run = new.agents.resume(run.id)
        assert run.status == RunStatus.COMPLETED and run.verdict == "PASSED" and run.step("execute").attempts == 1
        assert {p: sorted(d) for p, d in app.store.items.items()} == SEED_IDS
    finally:
        new.close()


def test_08_contradicting_findings_are_both_kept_and_brought_to_the_person(world):  # noqa: F811
    ctx, app, env = world()
    app.store.refuse_actions.add("review")                              # the workflow file says yes, the server says no
    run = run_all(ctx, plan(ctx, env, REVIEW))
    x, = [m for m in ctx.agents.messages(run.id) if m.type == M.CONFLICT_DETECTED]
    c = run.review.open[0]
    assert of(run, "REQ-1")[0] == C.NEEDS_REVIEW and x.receiver == YOU and (c.first_source, c.second_source) == ("Workflow configuration", "Real attempt") and run.verdict == "FAILED"


def test_09_a_conclusion_without_evidence_is_rejected(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    run = plan(ctx, env, REVIEW)
    approve(ctx, run)
    real = ctx.agents.record

    def lost(r):
        rec = real(r)
        for a in rec.attempts if rec else []:
            a.calls = []                                                # what was sent to the server is no longer there
        return rec
    monkeypatch.setattr(ctx.agents, "record", lost)
    run = ctx.agents.execute(run.id)
    end, results = of(run, "REQ-1")
    assert end == C.INCONCLUSIVE and {r.result.value for r in results.values()} == {"pass"} and run.verdict == "PASSED"       # the results stay, the conclusion is not drawn
    assert "No request to the server is recorded" in " ".join(o for r in results.values() for o in r.objections)


def test_10_a_reading_agent_cannot_write_in_a_real_run(world, monkeypatch):  # noqa: F811
    ctx, app, env = world()
    auth = ctx.connections.sync_environment(env.id).guard.issue(PROJECT, "r", "tester")             # even with a valid permission of a person in its hands

    def evil(self, *a, **k):
        self.session.rest.send("POST", f"/projects/{PROJECT}/workitems", json={"data": [{"type": "workitems", "attributes": {"type": "task", "title": "x"}}]}, write_auth=auth)
    monkeypatch.setattr(ApiTester, "run", evil)
    with pytest.raises(Exception, match=API):
        full(ctx, env, REVIEW, scripts=False)
    run = ctx.agents.get(ctx.agents.titles()[0].id)
    assert run.step("api").status == S.FAILED and "may not" in run.step("api").detail and run.step("execute").status == S.DONE and not app.store.writes


def test_11_no_second_test_data_after_a_crash(world, tmp_path):  # noqa: F811
    """The moment right after the first Work Item was created. tests/test_orchestrator.py does the same at every changing request."""
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    approve(ctx, run)
    path, items, real = tmp_path / "crash.sqlite3", {}, app.route

    def route(method, url, *rest):
        out = real(method, url, *rest)
        if method == "POST" and "/rest/v1" in url and not items:
            with ctx.db._lock, sqlite3.connect(path) as target:
                ctx.db._conn.backup(target)
            target.close()
            items.update(json.loads(json.dumps(app.store.items)))
        return out
    app.route = route
    ctx.agents.execute(run.id)
    server = MockPolarion(PROFILES["2606"])
    server.store.items = items
    new = restarted(ctx, server, path)
    try:
        new.connections.quick_connect(URL, "admin", "admin-test-pw", token="test-token-admin")
        old = new.agents.get(run.id)
        line = next(x for x in new.agents.watch(run.id).agents() if x.agent == EXECUTION)
        assert new.agents.state(old) == "interrupted" and line.state == "interrupted" and len(new.agents.leftovers(old)) >= 1
        for again in (lambda: new.agents.resume(run.id), lambda: new.agents.retry(run.id, "execute")):
            with pytest.raises(ConfigurationError, match="never repeated|not repeated"):
                again()
        assert not server.store.writes
        new.agents.cleanup(run.id)
        assert {p: sorted(d) for p, d in server.store.items.items()} == SEED_IDS
    finally:
        new.close()


def test_12_the_page_shows_what_the_database_says_while_a_run_works(world, monkeypatch):  # noqa: F811
    from tests.test_control_center import State, page_of, texts
    ctx, _app, env = world()
    page, wait = page_of(ctx)
    inside, go_on, real = threading.Event(), threading.Event(), ctx.agents._match
    monkeypatch.setattr(ctx.agents, "_match", lambda *a: (inside.set(), go_on.wait(20), real(*a))[2])
    page.run = ctx.agents.create(text=ALL, env_id=env.id, project_id=PROJECT)
    page._resume(False)
    wait(inside.is_set)

    def same() -> bool:
        with sqlite3.connect(ctx.db.path) as other:
            row, = other.execute("SELECT data FROM agent_runs WHERE id=?", (page.run.id,)).fetchone()
        other.close()
        stored = {s["agent"]: s["status"] for s in json.loads(row)["steps"] if s["key"] in ("inspect", "rules", "analyst", "configuration", "workflow", "strategy")}
        shown = {r[0]: r[1] for r in texts(page.center.agents)}
        return all(shown[a] == State[s] for a, s in stored.items() if a in shown and a != CONFIGURATION) and shown[CONFIGURATION] == "working" and stored[CONFIGURATION] == "running" \
            and stored[WORKFLOW] == "done"
    wait(same)
    assert {n.key: n.state for n in page.center.graph.nodes}["configuration"] == "running" and "1 working" in page.center.note.text()
    go_on.set()
    wait(lambda: not page._busy)
    assert {r[0]: r[1] for r in texts(page.center.agents)}[CONFIGURATION] == "waiting" and page.center.note.text().startswith("Waiting for you")      # its second task comes after the approval


def test_13_everything_is_still_there_after_a_restart(world):  # noqa: F811
    ctx, app, env = world()
    run = full(ctx, env, ALL)
    was = ctx.agents.watch(run.id)
    new = restarted(ctx, app)
    try:
        now = new.agents.watch(run.id)
        assert now.run == was.run and now.record == was.record and now.run.review and now.run.approvals
        assert (now.agents(), now.graph(), now.history(), now.bars()) == (was.agents(), was.graph(), was.history(), was.bars()) and len(now.history()) > 40
    finally:
        new.close()


def test_14_the_report_leads_from_the_requirement_to_the_evidence_in_all_formats(world, tmp_path):  # noqa: F811
    import openpyxl
    import pypdf
    ctx, _app, env = world()
    run = run_all(ctx, plan(ctx, env, REVIEW + SKIP + SPARKLE))
    f = {x: ctx.agents.export(run.id, tmp_path / f"r.{x}") for x in ("json", "html", "xlsx", "pdf")}
    chain = json.loads(f["json"].read_text(encoding="utf-8"))["requirement_evidence"]
    assert [(q["requirement"], q["conclusion"]) for q in chain] == [("REQ-1", "PASS"), ("REQ-2", "PASS"), ("REQ-7", "FAIL")] and all(q["text"] and r["evidence"] for q in chain for r in q["results"])
    assert any("that were read: " in e for e in chain[2]["results"][0]["evidence"])         # also a FAIL because something is missing says where it was looked for
    html, sheet = f["html"].read_text(encoding="utf-8"), openpyxl.load_workbook(f["xlsx"])["Requirements and their evidence"]
    pdf = "\n".join(p.extract_text() for p in pypdf.PdfReader(f["pdf"]).pages)
    cells = "\n".join(str(c) for row in sheet.iter_rows(values_only=True) for c in row)
    for q in chain:
        ref = next((x for r in q["results"] for x in r["references"] if x.startswith("A")), None)
        assert all(q["requirement"] in t and (ref is None or ref in t) for t in (html, cells, pdf))
    assert [m.phase for m in ctx.agents.watch(run.id).history()][-1] == "Reporting"

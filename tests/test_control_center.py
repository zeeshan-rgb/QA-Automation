"""Stage 7d: what the control center shows, retry of one step, and saying no to a plan (mock server)."""
import json
import time
from datetime import timedelta

import pytest

from pavs.domain.agents import AgentRun, RunStatus, RunStep, StepStatus as S
from pavs.domain.errors import ConfigurationError
from pavs.domain.models import utcnow
from pavs.domain.tasks import MessageType as M
from pavs.engines.agents.catalog import AGENTS, CONFIGURATION, EXECUTION, ORCHESTRATOR, REPORTING, REVIEWER, SCRIPTS
from pavs.services.monitor import APPROVAL, STATE, Axis, Bar, Watch, seconds_text
from pavs.services.orchestrator import Control, StillFailed
from pavs.services.roles import AppRole, RoleDenied

from tests.test_collaboration import full
from tests.test_orchestrator import bench, task  # noqa: F401
from tests.test_review import SPARKLE
from tests.test_workflow_agent import PROJECT, REVIEW, plan, run_all, world  # noqa: F401

State = STATE


def page_of(ctx):
    from PySide6 import QtWidgets
    from pavs.ui.pages.agents import AgentsPage
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    page = AgentsPage(ctx)

    def wait(cond, seconds=20):
        end = time.monotonic() + seconds
        while not cond() and time.monotonic() < end:
            qapp.processEvents()
            time.sleep(0.01)
        assert cond()
    return page, wait


def texts(t):
    return [[t.item(r, c).text() if t.item(r, c) else "" for c in range(t.columnCount())] for r in range(t.rowCount())]


def plan_with_real_names(ctx, env, monkeypatch):
    from pavs.engines.agents.configuration import map_names
    monkeypatch.setattr("pavs.services.agents.map_names", map_names)
    return plan(ctx, env, REVIEW)


def line(w, agent):
    return next(x for x in w.agents() if x.agent == agent)


# ---------------------------------------------------------------- what is shown comes from what was stored
def test_every_agent_is_listed_with_its_real_numbers(world):  # noqa: F811
    ctx, _app, env = world()
    run = full(ctx, env, REVIEW + SPARKLE)
    w = ctx.agents.watch(run.id)
    lines = {x.agent: x for x in w.agents()}
    assert [x.agent for x in w.agents()][:len(AGENTS)] == [a.name for a in AGENTS] and all(x.role for x in lines.values())
    assert lines[ORCHESTRATOR].state == "done" and lines[ORCHESTRATOR].finished == lines[ORCHESTRATOR].total == len(run.steps)
    assert (lines[REVIEWER].finished, lines[REVIEWER].total) == (3, 3) and lines[REPORTING].state == "pending" and lines["Requirement Analyst"].state == "skipped"
    spent = sum((a.finished_at - a.started_at).total_seconds() for a in ctx.agents.attempts(run.id) if a.agent == CONFIGURATION)
    assert lines[CONFIGURATION].seconds == pytest.approx(spent) and lines["Requirement Analyst"].seconds is None
    assert all(x.last_at and x.last for x in lines.values() if x.total)


def test_the_graph_is_the_one_the_orchestrator_uses(world):  # noqa: F811
    ctx, _app, env = world()
    run = plan(ctx, env, REVIEW)
    nodes = {n.key: n for n in ctx.agents.watch(run.id).graph()}
    assert nodes[APPROVAL].state == "you" and nodes["execute"].state == "pending" and nodes["browser"].needs == (APPROVAL,) and nodes["execute"].needs == ("browser",)
    before = {k: n.needs for k, n in nodes.items()}
    run = run_all(ctx, run)
    nodes = {n.key: n for n in ctx.agents.watch(run.id).graph()}
    assert {k: n.needs for k, n in nodes.items()} == before and nodes[APPROVAL].state == "done"             # as announced
    assert set(nodes["review"].needs) == {"compare", "evidence"} and "execute" in run.step("review").needs   # the direct lines only
    assert all(nodes[k].level < n.level for n in nodes.values() for k in n.needs if nodes[k].after_approval == n.after_approval)


def test_nothing_is_shown_as_working_when_nobody_works(world):  # noqa: F811
    ctx, _app, env = world()
    run = plan(ctx, env, REVIEW)
    from pavs.domain.tasks import TaskAttempt
    run.status, run.step("strategy").status = RunStatus.ANALYSING, S.RUNNING                                # as a crash leaves it
    ctx.agents.repo.save(run)
    ctx.agents.repo.start_attempt(TaskAttempt(run_id=run.id, key="strategy", agent="Test Strategy", attempt=2, started_at=utcnow() - timedelta(hours=5)))
    w = ctx.agents.watch(run.id)
    assert line(w, "Test Strategy").state == "interrupted" == next(n.state for n in w.graph() if n.key == "strategy") and line(w, ORCHESTRATOR).state == "interrupted"
    assert line(w, "Test Strategy").seconds < 60 and [b.status for b in w.bars()][-1] == "interrupted"      # five hours nobody worked are not counted as work
    ctx.agents._active[run.id] = Control()
    assert line(ctx.agents.watch(run.id), "Test Strategy").state == "running" and line(ctx.agents.watch(run.id), "Test Strategy").seconds > 5 * 3600 - 5
    del ctx.agents._active[run.id]


def test_the_history_names_every_phase_in_order(world, tmp_path):  # noqa: F811
    ctx, _app, env = world()
    run = full(ctx, env, REVIEW + SPARKLE)
    ctx.agents.export(run.id, tmp_path / "r.json")
    h = ctx.agents.watch(run.id).history()
    assert {m.phase for m in h} == {"Control", "Planning", "Assignment", "Checks", "Communication", "Review", "Approval", "Reporting"} and [m.at for m in h] == sorted(m.at for m in h)
    first = {p: next(i for i, m in enumerate(h) if m.phase == p) for p in ("Assignment", "Planning", "Approval", "Checks", "Reporting")}
    assert sorted(first, key=first.get) == ["Assignment", "Planning", "Approval", "Checks", "Reporting"]
    starts, ends = sum(m.what.startswith("Started: ") for m in h), sum(m.what.startswith("Finished: ") for m in h)
    assert starts == ends == len(ctx.agents.attempts(run.id)) and [m.who for m in h if "approved the plan" in m.what] == ["You"]


def test_the_details_of_an_agent_hold_what_the_brief_asks_for(world):  # noqa: F811
    ctx, _app, env = world()
    run = full(ctx, env, REVIEW + SPARKLE)
    w = ctx.agents.watch(run.id)
    d = dict(w.about(REVIEWER))
    assert {"Objective", "Assigned work", "Input", "Output", "Is allowed to", "Evidence", "Attempts and errors", "Activity"} <= set(d) and "Tools used" not in d       # it used none
    assert any("test results, version 1, from Test Execution" in x for x in d["Input"]) and any("review of the results, version 1" in x for x in d["Output"]) and any("message from" in x for x in d["Input"])
    tools = dict(w.about(EXECUTION))["Tools used"]
    assert len(tools) == len(ctx.agents.record(run).endpoints) and all("answer" in x for x in tools)
    assert "test-token" not in json.dumps([w.about(a.name) for a in AGENTS])


def test_a_run_of_the_first_versions_can_still_be_shown(world):  # noqa: F811
    ctx, _app, env = world()
    at = utcnow()
    run = AgentRun(task="old", status=RunStatus.COMPLETED, steps=[RunStep(key="inspect", agent="Polarion Discovery", title="Read", status=S.DONE, started_at=at, finished_at=at + timedelta(seconds=2)),
                                                                 RunStep(key="execute", agent=EXECUTION, title="Run", status=S.DONE, started_at=at + timedelta(seconds=3), finished_at=at + timedelta(seconds=4))])
    ctx.agents.repo.save(run)
    w = ctx.agents.watch(run.id)
    assert line(w, EXECUTION).seconds == pytest.approx(1) and len(w.bars()) == 2 and w.graph() and w.history() and w.together() == (1, 0.0, pytest.approx(3))
    page, _wait = page_of(ctx)
    page._fill_history(run.id)
    assert {r[0]: r[1] for r in texts(page.center.agents)}[REVIEWER] == "not in this run"


def test_long_pauses_are_drawn_short_and_nothing_overlaps_by_drawing():
    t = utcnow()
    s = lambda a, b: Bar("k", "A", "t", "done", t + timedelta(seconds=a), t + timedelta(seconds=b))  # noqa: E731
    ax = Axis([s(0, 4), s(3, 6), s(3600, 3604)])
    x = [ax.at(t + timedelta(seconds=n)) for n in (0, 3, 4, 6, 100, 3600, 3604)]
    assert x == sorted(x) and x[0] == 0 and x[-1] == pytest.approx(1) and len(ax.pauses) == 1 and ax.pauses[0][2] == pytest.approx(3594) and x[5] - x[3] == pytest.approx(Axis.PAUSE)
    many = Axis([s(100 * i, 100 * i + 1) for i in range(60)])
    assert many.at(t + timedelta(seconds=5901)) == pytest.approx(1) and all(b > a for _s, _e, a, b in many.parts)
    assert Axis([]).at(t) == 0 and [seconds_text(v) for v in (None, 0.01, 2, 75, 7300)] == ["-", "under 0.1 s", "2.0 s", "1 min 15 s", "2 h 1 min"]


def test_together_counts_real_overlap_only():
    t, run = utcnow(), AgentRun(task="t")
    from pavs.domain.tasks import TaskAttempt
    a = lambda k, x, y: TaskAttempt(run_id="r", key=k, agent=k, status="done", started_at=t + timedelta(seconds=x), finished_at=t + timedelta(seconds=y))  # noqa: E731
    w = lambda *xs: Watch(run, "completed", {}, list(xs), [], [], [], [], {}).together()  # noqa: E731
    assert w(a("a", 0, 4), a("b", 4, 6)) == (1, 0, 6) and w(a("a", 0, 4), a("b", 1, 3), a("c", 2, 5)) == (3, 3, 5) and w(a("a", 1, 1)) == (0, 0, 0)


# ---------------------------------------------------------------- one step again
def test_only_the_chosen_step_is_tried_again(bench):  # noqa: F811
    ok, did = {"a": False, "b": False}, []

    def work(k):
        def w(_t):
            did.append(k)
            if not ok[k]:
                raise ConfigurationError(f"{k} is broken")
        return w
    ts = [task("a", work("a")), task("b", work("b")), task("c", lambda t: did.append("c"), needs=("a",)), task("d", lambda t: did.append("d"), needs=("b",)), task("e", lambda t: did.append("e"))]
    with pytest.raises(ConfigurationError):
        bench(*ts)
    assert bench.status() == {"a": S.FAILED, "b": S.FAILED, "c": S.BLOCKED, "d": S.BLOCKED, "e": S.DONE}
    ok["a"] = True
    did.clear()
    run = bench.ctx.agents.get(bench.run.id)
    with pytest.raises(StillFailed, match="'a' worked this time. Still failed: 'b' .b is broken."):
        bench.ctx.agents.orchestrator.run(run, ts, Control(), None, None, "a")
    assert did == ["a", "c"] and bench.status() == {"a": S.DONE, "b": S.FAILED, "c": S.DONE, "d": S.BLOCKED, "e": S.DONE}
    ok["b"] = True
    assert bench.ctx.agents.orchestrator.run(bench.ctx.agents.get(run.id), ts, Control(), None, None, "b") and set(bench.status().values()) == {S.DONE} and did == ["a", "c", "b", "d"]


def test_what_cannot_be_tried_again_says_why(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    a = ctx.agents
    run = plan(ctx, env, REVIEW)
    assert "Only a step that failed" in a.why_no_retry(run, "rules") and "no such step" in a.why_no_retry(run, "x")
    monkeypatch.setattr("pavs.services.agents.map_names", lambda *x: 1 / 0)
    run = a.create(text=REVIEW, env_id=env.id, project_id=PROJECT)
    with pytest.raises(ZeroDivisionError):
        a.prepare(run.id)
    run = a.get(run.id)
    assert a.why_no_retry(run, "configuration") == "" and "'Match the requirements with the configuration' failed. Try that one again." in a.why_no_retry(run, "strategy")
    run.step("configuration").writes = True                              # as if it could have changed something
    assert "never repeated" in a.why_no_retry(run, "configuration")
    waiting, events = plan_with_real_names(ctx, env, monkeypatch), len(a.events(run.id))
    ctx.roles.set_role(AppRole.VIEWER)
    for no in (lambda: a.retry(run.id, "configuration"), lambda: a.reject(waiting.id)):
        with pytest.raises(RoleDenied):
            no()
    assert len(a.events(run.id)) == events and a.get(waiting.id).status == RunStatus.AWAITING_APPROVAL


# ---------------------------------------------------------------- saying no
def test_a_rejected_plan_never_runs(world):  # noqa: F811
    ctx, app, env = world()
    a, run = ctx.agents, plan(ctx, env, REVIEW)
    run = a.reject(run.id, "REQ-1 is wrong, password=hunter2x")
    assert run.status == RunStatus.REJECTED and run.rejection.by and "REQ-1 is wrong" in run.rejection.reason and "hunter2x" not in run.model_dump_json() and not a.can_resume(run)
    for no in (lambda: a.approve(run.id, {"x"}), lambda: a.execute(run.id), lambda: a.resume(run.id), lambda: a.prepare(run.id), lambda: a.reject(run.id)):
        with pytest.raises(ConfigurationError):
            no()
    assert not app.store.writes and a.record(run) is None
    w = a.watch(run.id)
    assert next(n.state for n in w.graph() if n.key == APPROVAL) == "failed" and w.history()[-1].phase == "Approval" and "rejected the plan" in w.history()[-1].what
    a.delete(run.id)


def test_a_plan_approved_once_and_rejected_later_does_not_run(world):  # noqa: F811
    ctx, app, env = world()
    a, run = ctx.agents, plan(ctx, env, REVIEW)
    a.approve(run.id, {c.id for c in a.plan(run).cases})
    run = a.get(run.id)
    run.status = RunStatus.AWAITING_APPROVAL                             # the checks changed after the approval
    a.repo.save(run)
    a.reject(run.id)
    with pytest.raises(ConfigurationError, match="rejected"):
        a.execute(run.id)
    assert not app.store.writes


# ---------------------------------------------------------------- the page
def test_the_page_rejects_and_tries_again(world, monkeypatch):  # noqa: F811
    from PySide6.QtWidgets import QInputDialog
    ctx, _app, env = world()
    page, wait = page_of(ctx)
    page.text.setPlainText(REVIEW)
    page.env_box.setCurrentIndex(page.env_box.findData(env.id))
    page.project_box.setCurrentIndex(page.project_box.findData(PROJECT))
    page.scripts.setChecked(True)
    real = ctx.agents._scripts
    monkeypatch.setattr(ctx.agents, "_scripts", lambda t: 1 / 0)
    page._start()
    assert page.tabs.currentWidget() is page.center and not page.request.isVisibleTo(page) and page.live.isActive() and not page.center.btn_retry.isEnabled()
    wait(lambda: not page._busy)
    c = page.center
    assert not page.live.isActive() and page.tabs.currentWidget() is c and c.agent == SCRIPTS and c.btn_retry.isVisibleTo(c) and c.btn_retry.isEnabled() and "division by zero" in c.about.toPlainText()
    c.agents.setCurrentCell(0, 0)
    assert c.agent == ORCHESTRATOR and not c.btn_retry.isVisibleTo(c)
    c._node("scripts")
    monkeypatch.setattr(ctx.agents, "_scripts", real)
    c.btn_retry.click()
    wait(lambda: not page._busy)
    assert page.tabs.currentIndex() == 0                                 # the outcome is a plan to look at
    assert page.run.status == RunStatus.AWAITING_APPROVAL and c.btn_plan.isVisibleTo(c) and not page.btn_reject.isHidden() and "attempt 1: failed" in c.about.toPlainText() and "attempt 2: finished" in c.about.toPlainText()
    c._node(APPROVAL)
    assert "waiting for you" in c.about.toPlainText()
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("", False))
    page._reject()
    assert page.run.status == RunStatus.AWAITING_APPROVAL                # cancelled the question, so nothing was decided
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("not now", True))
    page._reject()
    assert page.run.status == RunStatus.REJECTED and "You rejected" in page.state.text() and page.btn_reject.isHidden() and not page.btn_approve.isEnabled() and "not now" in c.about.toPlainText()
    page._show_request(True)
    assert page.request.isVisibleTo(page) and page.btn_new.text() == "Hide the request"


def test_the_page_follows_what_needs_attention_until_somebody_selects(world):  # noqa: F811
    ctx, _app, env = world()
    page, _wait = page_of(ctx)
    run = plan(ctx, env, REVIEW)
    c = page.center
    w = ctx.agents.watch(run.id)
    c.show_run(w)
    assert c.agent == ORCHESTRATOR
    w.run.step("strategy").status = S.FAILED
    c.show_run(w)
    assert (c.agent, c.step) == ("Test Strategy", "strategy")
    c.choose(REVIEWER)
    c.show_run(w)
    assert c.agent == REVIEWER


def test_the_drawings_can_be_used_and_draw_every_state(world):  # noqa: F811
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent
    ctx, _app, env = world()
    run = full(ctx, env, REVIEW + SPARKLE)
    page, _wait = page_of(ctx)
    c = page.center
    g, t = c.graph, c.timeline
    g.resize(1100, 500), t.resize(900, 400)
    g.grab(), t.grab()
    boxes = list(g._places.values())
    assert set(g._places) == {s.key for s in run.steps} | {APPROVAL} and not any(a.intersects(b) for i, a in enumerate(boxes) for b in boxes[i + 1:])
    press = lambda w, at: w.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, QPointF(at), QPointF(at), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))  # noqa: E731
    press(g, g._places["execute"].center())
    assert (c.agent, c.step, c.agents.item(c.agents.currentRow(), 0).text()) == (EXECUTION, "execute", EXECUTION)
    g.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier))
    assert c.step == "compare" and c.agent == CONFIGURATION
    b, r = t._rects()[0]
    press(t, r.center())
    assert c.agent == b.agent and all(q.left() >= t.LEFT and q.right() <= t.width() for _b, q in t._rects())
    w = c.watch
    for state in S:
        for s in w.run.steps:
            s.status = state
        c.show_run(w)
        g.grab()
    assert "finished" in g.accessibleDescription() or g.accessibleDescription()
    c.show_run(None)
    g.grab(), t.grab()
    assert c.agents.rowCount() == 0 and "No run yet" in c.note.text()

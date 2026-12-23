"""Stage 7a: task graph, parallel tasks, limits, retries, pause, permissions per agent, and what a crash leaves behind (mock server)."""
import copy
import sqlite3
import threading
from collections import Counter

import httpx
import pytest

from mock_polarion import PROFILES, MockPolarion
from pavs.app import build_context
from pavs.domain.agents import AgentRun, ExecutionMode, RunStatus, RunStep, StepStatus
from pavs.domain.errors import ConfigurationError, PolarionApiError, TransportError, WriteNotAuthorized
from pavs.domain.tasks import Actor, Permission as P, PermissionRefused, act_as
from pavs.engines.agents.catalog import AGENTS, CONFIGURATION, DISCOVERY, EVIDENCE, EXECUTION, WORKFLOW
from pavs.engines.agents.graph import GraphError, Task, blocked_by, check, ready
from pavs.engines.testing.calls import EndpointLog, watch
from pavs.infra.vault import MemoryBackend
from pavs.services.agents import _new_steps
from pavs.services.orchestrator import Control, RunCancelled, TaskTimeout
from pavs.services.resources import Resources, Use, project_data

from tests.test_workflow_agent import PROJECT, REVIEW, SEED_IDS, SKIP, URL, nothing_left, plan, run_all, world  # noqa: F401

S = StepStatus
WAIT = 20                               # only reached when something is broken


@pytest.fixture
def bench(tmp_path):
    """A run with free choice of tasks, on a real database, without a server."""
    ctx = build_context(db_path=tmp_path / "o.sqlite3", vault_backend=MemoryBackend(), log_to_file=False)
    ctx.agents.orchestrator.retry_wait = (0.0,)

    def go(*tasks, run=None, control=None, progress=None):
        run = run or AgentRun(task="t", steps=[RunStep(key=t.key, agent=t.agent, title=t.key) for t in tasks])
        ctx.agents.repo.save(run)
        go.run = run
        return ctx.agents.orchestrator.run(run, list(tasks), control or Control(), progress)
    go.ctx, go.status = ctx, lambda: {s.key: s.status for s in go.ctx.agents.get(go.run.id).steps}
    yield go
    ctx.close()


def task(key, work=lambda t: None, agent=CONFIGURATION, **kw):
    return Task(key, agent, work, **kw)


# ---------------------------------------------------------------- the graph
def test_a_wrong_graph_is_refused_before_anything_runs():
    a, b = task("a", needs=("b",)), task("b", needs=("a",))
    with pytest.raises(GraphError, match="wait for each other: a, b"):
        check([a, b, task("c")])
    with pytest.raises(GraphError, match="needs 'x', which does not exist"):
        check([task("a", needs=("x",))])
    with pytest.raises(GraphError, match="same name"):
        check([task("a"), task("a")])
    with pytest.raises(GraphError, match="It is not allowed to"):
        check([task("a", agent=DISCOVERY, may=frozenset({P.TEST_DATA}))])


def test_order_priority_and_what_a_failure_blocks():
    ts = check([task("d", needs=("b",)), task("b", needs=("a",)), task("c"), task("a"), task("e", priority=5)])
    assert [t.key for t in ts] == ["c", "a", "e", "b", "d"]
    st = dict.fromkeys("abcde", S.PENDING)
    assert [t.key for t in ready(ts, st)] == ["e", "c", "a"]
    assert blocked_by(ts, st | {"a": S.FAILED, "c": S.DONE, "e": S.DONE}) == {"b": "a", "d": "a"}


def test_only_one_agent_may_create_test_data_and_nobody_more():
    assert [a.name for a in AGENTS if P.TEST_DATA in a.may] == [EXECUTION]


# ---------------------------------------------------------------- scenarios 1 and 2: together, and one after the other
def test_independent_tasks_really_run_at_the_same_time(bench):
    meet = threading.Barrier(2, timeout=WAIT)               # each waits inside its work until the other one is there too
    assert bench(task("a", lambda t: meet.wait()), task("b", lambda t: meet.wait()))
    a, b = bench.ctx.agents.attempts(bench.run.id)
    assert max(a.started_at, b.started_at) < min(a.finished_at, b.finished_at)


def test_with_one_at_a_time_nothing_overlaps(bench):
    bench.ctx.agents.set_parallel(1)
    seen, most = [], []

    def work(t):
        seen.append(t.task.key)
        most.append(sum(s == S.RUNNING for s in bench.status().values()))
    assert bench(*(task(k, work) for k in "abc")) and seen == ["a", "b", "c"] and set(most) == {1}
    with pytest.raises(ConfigurationError):
        bench.ctx.agents.set_parallel(7)


def test_a_dependent_task_waits_and_sees_the_result(bench):
    def first(t):
        t.run.release = "2606"
        t.step.detail = "read"
    got = []
    assert bench(task("late", lambda t: got.append(t.run.release), needs=("early",)), task("early", first, gives=("release",)))
    early, late = bench.ctx.agents.attempts(bench.run.id)
    assert got == ["2606"] and early.key == "early" and early.finished_at <= late.started_at
    assert bench.ctx.agents.get(bench.run.id).step("late").needs == ["early"] and bench.run.step("early").detail == "read"


def test_parallel_results_do_not_overwrite_each_other(bench):
    meet = threading.Barrier(3, timeout=WAIT)

    def give(field, value):
        def work(t):
            meet.wait()
            setattr(t.run, field, value)
            t.keep()
            meet.wait()
        return work
    assert bench(task("a", give("notes", ["a"]), gives=("notes",)), task("b", give("untested", ["b"]), gives=("untested",)), task("c", give("release", "c"), gives=("release",)))
    run = bench.ctx.agents.get(bench.run.id)
    assert (run.notes, run.untested, run.release) == (["a"], ["b"], "c")


def test_a_task_cannot_change_what_is_not_its_result(bench):
    def work(t):
        t.run.verdict = "PASSED"
    with pytest.raises(RuntimeError, match="changed verdict"):
        bench(task("a", work, gives=("notes",)))
    assert bench.ctx.agents.get(bench.run.id).verdict == "" and bench.status() == {"a": S.FAILED}


# ---------------------------------------------------------------- scenarios 5 and 6: failures, retries, limits
def test_a_failure_stops_only_what_depends_on_it(bench):
    ran = []

    def fail(t):
        raise ConfigurationError("broken")
    ts = [task("bad", fail), task("after", ran.append, needs=("bad",)), task("later", ran.append, needs=("after",)), task("ok", lambda t: None), task("then", lambda t: None, needs=("ok",))]
    with pytest.raises(ConfigurationError, match="broken"):
        bench(*ts)
    assert bench.status() == {"bad": S.FAILED, "after": S.BLOCKED, "later": S.BLOCKED, "ok": S.DONE, "then": S.DONE} and not ran
    assert "'bad' failed" in bench.run.step("later").detail
    finished = bench.run.step("ok").finished_at
    ts[0] = task("bad")
    assert bench(*ts, run=bench.run) and len(ran) == 2 and bench.run.step("ok").finished_at == finished       # only the rest is done


@pytest.mark.parametrize("problem, tries", [(TransportError("no network"), 3), (PolarionApiError(503, "busy"), 3), (PolarionApiError(403, "denied"), 1), (ConfigurationError("x"), 1)])
def test_only_temporary_problems_are_tried_again(bench, problem, tries):
    def work(t):
        raise problem
    with pytest.raises(type(problem)):
        bench(task("a", work, agent=DISCOVERY))
    got = bench.ctx.agents.attempts(bench.run.id)
    assert [(a.attempt, a.status) for a in got] == [(i + 1, "failed") for i in range(tries)] and bench.run.step("a").attempts == tries


def test_a_retry_that_works_is_a_success(bench):
    left = [1]

    def work(t):
        if left.pop() if left else 0:
            raise TransportError("no network")
    assert bench(task("a", work, agent=DISCOVERY)) and [a.status for a in bench.ctx.agents.attempts(bench.run.id)] == ["failed", "done"]


def test_a_task_that_may_write_is_never_tried_again(bench):
    calls = []

    def work(t):
        calls.append(1)
        t.step.writes = True
        t.keep()
        raise TransportError("no network")
    write = task("a", work, agent=EXECUTION, may=frozenset({P.TEST_DATA}))
    with pytest.raises(TransportError):
        bench(write)
    with pytest.raises(ConfigurationError, match="not repeated automatically"):
        bench(write, run=bench.ctx.agents.get(bench.run.id))
    assert len(calls) == 1


def test_a_reading_task_over_its_limit_is_given_up_and_its_late_result_ignored(bench):
    go_on, ended = threading.Event(), threading.Event()
    orch, name = bench.ctx.agents.orchestrator, Use(("thing",), alone=True)
    orch.limit_s["slow"] = 0.05

    def work(t):
        assert go_on.wait(WAIT)
        t.run.notes = ["too late"]
        try:
            t.keep()
        finally:
            ended.set()
    with pytest.raises(TaskTimeout, match="longer than"):
        bench(task("slow", work, gives=("notes",), uses=(name,)), task("other"))
    assert bench.status() == {"slow": S.FAILED, "other": S.DONE}
    assert not orch.resources.take("me", (name,))           # the thread is still there, so what it uses is not free
    go_on.set()
    assert ended.wait(WAIT) and bench.ctx.agents.get(bench.run.id).notes == []


def test_a_writing_task_has_no_limit(bench):
    bench.ctx.agents.orchestrator.limit_s["w"] = 0.001
    assert bench(task("w", lambda t: threading.Event().wait(0.1), agent=EXECUTION, may=frozenset({P.TEST_DATA})))


# ---------------------------------------------------------------- stop, pause, crash of the application
def test_stop_reaches_every_working_task(bench):
    control, both = Control(), threading.Barrier(2, timeout=WAIT)

    def work(t):
        if both.wait() == 0:
            control.cancel()
        assert t.cancel.wait(WAIT)
    with pytest.raises(RunCancelled):
        bench(task("a", work), task("b", work), task("c", needs=("a",)), control=control)
    assert bench.status() == {"a": S.FAILED, "b": S.FAILED, "c": S.PENDING}
    assert {a.status for a in bench.ctx.agents.attempts(bench.run.id)} == {"stopped"}


def test_pause_finishes_what_works_and_starts_nothing(world, monkeypatch):  # noqa: F811
    ctx, app, env = world()
    run = ctx.agents.create(text=REVIEW, env_id=env.id, project_id=PROJECT)
    run = ctx.agents.prepare(run.id, progress=lambda m, p: ctx.agents.pause(run.id))
    assert run.status == RunStatus.PAUSED and ctx.agents.state(run) == "paused" and ctx.agents.can_resume(run)
    assert [s.status for s in run.steps[:3]] == [S.DONE, S.PENDING, S.PENDING] and not ctx.agents.pause(run.id)
    again = build_context(db_path=ctx.db.path, vault_backend=MemoryBackend(), http_transport=httpx.WSGITransport(app=app), log_to_file=False)       # as after a restart
    try:
        reads = again.agents.get(run.id).step("inspect").finished_at
        done = again.agents.resume(run.id)
        assert done.status == RunStatus.AWAITING_APPROVAL and done.step("inspect").finished_at == reads and len(done.scenarios) == len(plan(ctx, env, REVIEW).scenarios)
    finally:
        again.close()


def test_a_run_can_be_paused_before_the_results_are_analysed(world):  # noqa: F811
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    run = ctx.agents.execute(run.id, progress=lambda m, p: ctx.agents.pause(run.id))
    assert run.status in (RunStatus.PAUSED,) and run.step("execute").status in (S.PENDING, S.DONE)
    run = ctx.agents.resume(run.id)
    while run.status == RunStatus.PAUSED:
        run = ctx.agents.resume(run.id)
    assert run.status == RunStatus.COMPLETED and run.verdict == "PASSED" and run.step("execute").attempts == 1 and nothing_left(ctx, app, env)


def test_a_crash_at_any_request_leaves_nothing_unknown_and_nothing_twice(world, tmp_path):  # noqa: F811
    """The database and the server are copied right before and right after every changing request: as if the program had died there."""
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW + SKIP)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    crashes, real = [], app.route

    def snap(when):
        path = tmp_path / f"crash{len(crashes)}.sqlite3"
        with ctx.db._lock, sqlite3.connect(path) as target:
            ctx.db._conn.backup(target)
        target.close()
        crashes.append((when, path, copy.deepcopy(app.store.items)))

    def route(method, path, query, headers, body):
        if "/rest/v1" not in path or method == "GET":
            return real(method, path, query, headers, body)
        snap(f"before {method}")
        out = real(method, path, query, headers, body)
        snap(f"after {method}")
        return out
    app.route = route
    assert ctx.agents.execute(run.id).verdict == "PASSED"
    assert {w for w, *_ in crashes} >= {"before POST", "after POST", "before PATCH", "after PATCH", "before DELETE", "after DELETE"}
    for when, path, items in crashes:
        server = MockPolarion(PROFILES["2606"])
        server.store.items = items
        new = build_context(db_path=path, vault_backend=MemoryBackend(), http_transport=httpx.WSGITransport(app=server), log_to_file=False)
        try:
            e = new.connections.quick_connect(URL, "admin", "admin-test-pw", token="test-token-admin").environment
            old = new.agents.get(run.id)
            assert new.agents.state(old) == "interrupted" and old.step("execute").interrupted_write, when
            known, there = new.agents.leftovers(old), [i["title"] for p in items for i in items[p].values() if i["title"].startswith("[PAVS-")]
            assert set(there) <= {a.title for a in known}, when                     # no item in the project that nobody knows about
            with pytest.raises(ConfigurationError, match="not repeated automatically"):
                new.agents.resume(run.id)
            assert not server.store.writes
            new.agents.cleanup(run.id)
            assert {p: sorted(d) for p, d in server.store.items.items()} == SEED_IDS and not new.agents.leftovers(old), when
        finally:
            new.close()


def test_an_attempt_cut_off_by_a_crash_stays_in_the_history(bench):
    from pavs.domain.tasks import TaskAttempt
    ts = [task("a")]
    bench(*ts)
    bench.run.step("a").status = S.RUNNING
    bench.ctx.agents.repo.start_attempt(TaskAttempt(run_id=bench.run.id, key="a", agent=CONFIGURATION, attempt=2))
    bench.run.step("a").attempts = 2
    bench(*ts, run=bench.run)
    assert [(a.attempt, a.status) for a in bench.ctx.agents.attempts(bench.run.id)] == [(1, "done"), (2, "interrupted"), (3, "done")]
    bench.ctx.agents.delete(bench.run.id)
    assert not bench.ctx.agents.attempts(bench.run.id)


# ---------------------------------------------------------------- scenario 10: permissions
def test_an_agent_that_only_reads_cannot_write_whatever_it_is_given(world):  # noqa: F811
    ctx, app, env = world()
    s = ctx.connections.sync_environment(env.id)
    auth = s.guard.issue(PROJECT, "r", "tester")                    # a valid one, made by a person
    body = {"data": [{"type": "workitems", "attributes": {"type": "task", "title": "x"}}]}
    with act_as(Actor(DISCOVERY, frozenset({P.READ_CONFIG, P.READ_API}))):
        s.rest.send("GET", f"/projects/{PROJECT}/workitems")
        with pytest.raises(WriteNotAuthorized, match="Polarion Discovery"):
            s.rest.send("POST", f"/projects/{PROJECT}/workitems", json=body, write_auth=auth)
        with pytest.raises(WriteNotAuthorized, match="may not"):
            s.guard.issue(PROJECT, "r", "tester")
        with pytest.raises(PermissionRefused, match="AI model"):
            ctx.llm.gateway("any")
        with pytest.raises(PermissionRefused, match="browser"):
            ctx.agents.browser.inspect(URL, PROJECT, [], None)
    with act_as(Actor(EVIDENCE, frozenset({P.READ_LOGS}))), pytest.raises(PermissionRefused, match="project configuration"):
        s.rest.send("GET", f"/projects/{PROJECT}/workitems")
    assert not app.store.writes


def test_in_read_only_mode_even_the_execution_agent_cannot_write(world):  # noqa: F811
    ctx, _, env = world()
    for mode, may in ((ExecutionMode.INSPECT, False), (ExecutionMode.CONTROLLED, True)):
        run = plan(ctx, env, REVIEW, mode)
        tasks = check(ctx.agents._check_tasks(run, set(), [], False, None))
        assert {t.key: t.may_write for t in tasks if t.may_write} == ({"execute": True} if may else {})
        assert not any(t.may_write for t in check(ctx.agents._plan_tasks(run, False)))


# ---------------------------------------------------------------- resources and connections
def test_creating_test_data_has_the_project_for_itself():
    r, read, write = Resources(), (project_data("e", "p"),), (project_data("e", "p", alone=True),)
    assert r.take("a", read) and r.take("b", read) and not r.take("c", write) and r.take("d", (project_data("e", "other", alone=True),))
    r.give_back("a"), r.give_back("b")
    assert r.take("c", write) and not r.take("a", read)
    with pytest.raises(ConfigurationError, match="Another run is working in project 'p'"), r.person(read[0]):
        pytest.fail("must not start")
    r.give_back("c")
    with r.person(write[0]):
        assert not r.take("a", read)
    assert r.take("a", read)


def test_two_writing_tasks_of_a_project_follow_each_other(bench):
    now, most = [], []

    def work(t):
        now.append(1)
        most.append(len(now))
        threading.Event().wait(0.03)
        now.pop()
    use = (project_data("e", "p", alone=True),)
    assert bench(*(task(k, work, uses=use) for k in "abc")) and most == [1, 1, 1]


def test_no_cleanup_while_a_run_is_creating_items(world, monkeypatch):  # noqa: F811
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    problems, real = [], app.store.patch

    def patch(*a):
        def person():
            for work in (lambda: ctx.testing.cleanup(env.id, PROJECT), lambda: ctx.testing.run(env.id, PROJECT)):
                try:
                    work()
                except ConfigurationError as exc:
                    problems.append(str(exc))
        t = threading.Thread(target=person)
        t.start(), t.join(WAIT)
        return real(*a)
    monkeypatch.setattr(app.store, "patch", patch)
    assert ctx.agents.execute(run.id).verdict == "PASSED" and problems and all("Another run is working" in p for p in problems)


def test_evidence_holds_only_the_requests_of_its_own_task(world):  # noqa: F811
    ctx, _, env = world()
    s = ctx.connections.session(env.id)
    get = lambda name: s.transport.request("GET", f"{URL}/rest/v1/projects/{name}", provider="rest")  # noqa: E731
    log = EndpointLog()
    log.attach(s)
    with watch(s, []) as w:
        other = threading.Thread(target=lambda: [get("OTHER") for _ in range(5)])
        other.start(), other.join(WAIT)
        get("MINE")
    log.detach()
    assert Counter(c.endpoint.rsplit("/", 1)[1] for c in w.calls) == {"MINE": 1} and [u.count for u in log.uses()] == [1] and not s.transport.recorder.listeners


def test_connecting_again_does_not_disturb_a_run(world):  # noqa: F811
    ctx, app, env = world()
    base = {r.check_id: r.status for r in ctx.testing.run(env.id, PROJECT).results}
    old, real, done = ctx.connections.session(env.id), app.route, []

    def route(*a):
        if not done and "/projects/acme_demo/" in a[1]:         # in the middle of reading
            done.append(1)
            t = threading.Thread(target=lambda: ctx.connections.connect(ctx.environments.get(env.id)))
            t.start(), t.join(WAIT)
            done.append(old.closed)
        return real(*a)
    app.route = route
    assert {r.check_id: r.status for r in ctx.testing.run(env.id, PROJECT).results} == base
    assert done == [1, False] and old.closed and ctx.connections.session(env.id) is not old and not ctx.connections._retired


def test_a_server_excluded_during_a_run_is_not_asked_again(world):  # noqa: F811
    ctx, _, env = world()
    with ctx.connections.use():
        s = ctx.connections.session(env.id)
        ctx.access.set_excluded(["mock.test"])
        assert ctx.connections.session(env.id) is None and s.closed


# ---------------------------------------------------------------- the same results as before
@pytest.mark.parametrize("profile", ["2410", "2506", "2512", "2606"])
def test_same_results_one_after_another_and_in_parallel(world, profile):  # noqa: F811
    ctx, app, env = world(profile=profile)
    text = REVIEW + SKIP + "REQ-3: The role auditor must exist.\nREQ-4: The link role verifies must not exist.\n"

    def facts(n):
        ctx.agents.set_parallel(n)
        run = plan(ctx, env, text)
        titles = {c.id: c.title for c in ctx.agents.plan(run).cases}
        run = run_all(ctx, run, include_health=True)
        assert run.status == RunStatus.COMPLETED and [s.key for s in run.steps] == [s.key for s in _new_steps()] and nothing_left(ctx, app, env)
        return (run.verdict, [(r.requirement_label or r.check_id[:3], r.name, r.status, r.expected) for r in ctx.agents.record(run).results], [(s.title, s.why_not) for s in run.scenarios],
                sorted((titles[k], m.testability, m.mechanism) for k, m in run.methods.items()), [(d.title, d.kind, d.severity, d.basis) for d in run.defects],
                [(a.area, a.requirement_results) for a in run.areas], run.untested, [(s.key, s.status) for s in run.steps])
    assert facts(1) == facts(3)


# ---------------------------------------------------------------- the page
def test_the_page_pauses_resumes_and_shows_what_was_not_started(world, monkeypatch):  # noqa: F811
    import time
    from PySide6 import QtWidgets
    from pavs.ui.pages.agents import AgentsPage
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    ctx, app, env = world()

    def wait(cond):
        end = time.monotonic() + WAIT
        while not cond() and time.monotonic() < end:
            qapp.processEvents()
            time.sleep(0.01)
        assert cond()
    page = AgentsPage(ctx)
    assert page.parallel.value() == 3 and "create and delete temporary test items" in next(
        page.agents.item(i, 4).text() for i in range(page.agents.rowCount()) if page.agents.item(i, 0).text() == EXECUTION)
    page.parallel.setValue(2)
    assert ctx.agents.parallel == 2
    run = page.run = ctx.agents.create(text=REVIEW, env_id=env.id, project_id=PROJECT)
    inside, go_on, real = threading.Event(), threading.Event(), ctx.inspection.inspect

    def slow(*a, **k):
        inside.set()
        assert go_on.wait(WAIT)
        return real(*a, **k)
    monkeypatch.setattr(ctx.inspection, "inspect", slow)
    page._resume(False)
    wait(inside.is_set)
    assert page.btn_pause.isVisibleTo(page) and page.btn_pause.isEnabled()
    page._pause()
    go_on.set()
    wait(lambda: not page._busy)
    assert ctx.agents.state(ctx.agents.get(run.id)) == "paused" and "Paused by you" in page.state.text() and page.btn_resume.isVisibleTo(page) and not page.btn_pause.isVisibleTo(page)
    monkeypatch.setattr("pavs.services.agents.map_names", lambda *a: 1 / 0)
    page._resume(False)
    wait(lambda: not page._busy)
    run = ctx.agents.get(run.id)
    assert (run.step("configuration").status, run.step("workflow").status, run.status) == (S.FAILED, S.DONE, RunStatus.FAILED)
    assert run.step("workflow").started_at and "division by zero" in page.state.text()

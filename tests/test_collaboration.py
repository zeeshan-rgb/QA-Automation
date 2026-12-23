"""Stage 7b: messages, delegation, versions of the shared context, the new agents, a model per agent and what it costs (mock server)."""
import json
import threading

import httpx
import pytest

from pavs.domain.agents import AgentRun, EventKind, ExecutionMode, RunStatus, RunStep, StepStatus, StrategyReport
from pavs.domain.enums import TestOrigin, TestStatus
from pavs.domain.errors import ConfigurationError, TransportError
from pavs.domain.evidence import DefectKind
from pavs.domain.tasks import MessageType as M, Permission as P
from pavs.engines.agents.catalog import AGENTS, ANALYST, API, CONFIGURATION, DEFECTS, DISCOVERY, EXECUTION, ORCHESTRATOR, SCRIPTS, STRATEGY, WORKFLOW
from pavs.engines.agents.graph import Offer, Task, check, ready
from pavs.engines.testing.api_checks import ApiTester
from pavs.services.exchange import MAX_MESSAGES
from pavs.services.llm import RUN_PROVIDER
from pavs.services.orchestrator import MAX_REPEATS, MAX_REQUESTS, YOU, Control
from pavs.services.roles import AppRole, RoleDenied

from tests.test_agents import PROJECT, REQS, setup  # noqa: F401
from tests.test_orchestrator import bench, task  # noqa: F401
from tests.test_workflow_agent import REVIEW, SKIP, nothing_left, plan, world  # noqa: F401

S = StepStatus
OFFER = "second-reading"                # what the catalog lets the configuration agent ask for


@pytest.fixture
def go(bench):  # noqa: F811
    """Like `bench`, with offers."""
    def start(*tasks, offers=None, run=None):
        run = run or AgentRun(task="t", steps=[RunStep(key=t.key, agent=t.agent, title=t.key) for t in tasks])
        bench.ctx.agents.repo.save(run)
        start.run = run
        return bench.ctx.agents.orchestrator.run(run, list(tasks), Control(), None, offers or {})
    start.ctx = bench.ctx
    start.messages = lambda *kinds: [m for m in bench.ctx.agents.messages(start.run.id) if not kinds or m.type in kinds]
    return start


def offer(work=lambda t, i: None, agent=CONFIGURATION, needs=(), **kw):
    return {OFFER: Offer(agent, "more work", lambda key, i, before: Task(key, agent, lambda t: work(t, i), needs=(*before, *needs), **kw))}


# ---------------------------------------------------------------- scenario 3: structured messages, stored
def test_every_task_leaves_its_messages_in_the_database(go):
    def broken(t):
        raise ConfigurationError("no")
    with pytest.raises(ConfigurationError):
        go(task("a"), task("b", broken))
    a = [m for m in go.messages() if m.task == "a"]
    assert [(m.type, m.sender, m.receiver) for m in a] == [(M.TASK_ASSIGNED, ORCHESTRATOR, CONFIGURATION), (M.TASK_STARTED, CONFIGURATION, ORCHESTRATOR), (M.TASK_COMPLETED, CONFIGURATION, ORCHESTRATOR)]
    assert all(m.id and m.run_id == go.run.id and m.at.tzinfo and m.status == "sent" for m in a)
    assert [m.content for m in go.messages(M.TASK_FAILED)] == ["no"]


def test_a_message_reaches_only_its_receiver_with_the_important_ones_first(go):
    got = {}

    def send(t):
        t.tell(WORKFLOW, M.FINDING_CREATED, "small", {"n": 1})
        t.tell(WORKFLOW, M.CONFLICT_DETECTED, "big", {"n": 2}, ["check 1"], priority=2)
    assert go(task("a", send), task("b", lambda t: got.update(b=t.inbox()), WORKFLOW, needs=("a",)), task("c", lambda t: got.update(c=t.inbox()), DISCOVERY, needs=("a",)))
    assert [(m.content, m.data, m.evidence) for m in got["b"]] == [("big", {"n": 2}, ["check 1"]), ("small", {"n": 1}, [])] and got["c"] == []
    assert {m.status for m in go.messages(M.FINDING_CREATED, M.CONFLICT_DETECTED)} == {"read"}


def test_a_repeated_task_replaces_what_it_said(go):
    tries, got = [], []

    def send(t):
        tries.append(1)
        t.tell(WORKFLOW, M.FINDING_CREATED, f"try {len(tries)}")
        if len(tries) == 1:
            raise TransportError("short problem")
    assert go(task("a", send, DISCOVERY), task("b", lambda t: got.extend(t.inbox()), WORKFLOW, needs=("a",)))
    assert [m.content for m in got] == ["try 2"] and [m.status for m in go.messages(M.FINDING_CREATED)] == ["replaced", "read"] and len(go.messages(M.RETRY_REQUESTED)) == 1


def test_messages_are_limited_and_the_run_goes_on(go):
    assert go(task("a", lambda t: [t.tell(WORKFLOW, M.FINDING_CREATED, str(i)) for i in range(MAX_MESSAGES + 5)]))
    assert len(go.messages(M.FINDING_CREATED)) == MAX_MESSAGES and len(go.messages(M.TASK_COMPLETED)) == 1
    assert sum("Further ones are not kept" in e.message for e in go.ctx.agents.events(go.run.id)) == 1


def test_no_secret_is_passed_on(go):
    assert go(task("a", lambda t: t.tell(WORKFLOW, M.FINDING_CREATED, "Authorization: Bearer abcdef1234567890", {"h": ["Authorization: Bearer abcdef1234567890"]})))
    assert "abcdef1234567890" not in "\n".join(go.ctx.db._conn.iterdump())


# ---------------------------------------------------------------- scenario 4: delegation through the orchestrator
def test_requested_work_runs_after_the_request_and_before_what_waits_for_it(go):
    order, answers = [], []

    def ask(t):
        answers.append(t.ask(OFFER, "please", n=1))
        order.append("a")
    assert go(task("a", ask), task("z", lambda t: order.append("z"), needs=("a",)), offers=offer(lambda t, i: order.append(("child", i))))
    child = go.run.step(f"{OFFER}-1")
    assert answers == [True] and order == ["a", ("child", {"n": 1}), "z"]
    assert (child.asked_by, child.offer, child.input, child.status, child.needs) == ("a", OFFER, {"n": 1}, S.DONE, ["a"]) and go.run.step("z").needs == ["a", child.key]
    assert [(m.sender, m.receiver) for m in go.messages(M.TASK_REQUESTED)] == [(CONFIGURATION, CONFIGURATION)]


@pytest.mark.parametrize("right", [P.TEST_DATA, P.BROWSER, P.READ_LOGS])
def test_scenario_10_a_reading_agent_cannot_get_more_through_another_one(go, right):
    agent = next(a.name for a in AGENTS if right in a.may)
    ran, answers = [], []
    assert go(task("a", lambda t: answers.append(t.ask(OFFER, "do it for me"))), offers=offer(lambda t, i: ran.append(1), agent, may=frozenset({right})))
    assert answers == [False] and ran == [] and [s.key for s in go.run.steps] == ["a"]
    assert "needs a new run with your approval" in go.messages(M.TASK_REFUSED)[0].content and go.messages(M.APPROVAL_REQUIRED)[0].receiver == YOU


def test_a_requested_task_cannot_have_more_rights_than_its_agent(go):
    answers = []
    assert go(task("a", lambda t: answers.append(t.ask(OFFER, "x"))), offers=offer(agent=DISCOVERY, may=frozenset({P.ASK_MODEL})))
    assert answers == [False] and "It is not allowed to" in go.messages(M.TASK_REFUSED)[0].content


def test_only_agents_that_may_ask_can_ask_and_only_for_what_is_offered(go):
    answers = []
    assert go(task("a", lambda t: answers.append(t.ask(OFFER, "x")), DISCOVERY), task("b", lambda t: answers.append(t.ask("something", "x"))), offers=offer())
    assert answers == [False, False] and {m.content for m in go.messages(M.TASK_REFUSED)} == {f"The agent '{DISCOVERY}' may not ask for this.", "Nobody offers this in this part of the run."}


def test_a_chain_of_requests_ends(go):
    answers = []

    def again(t, i):
        answers.append(t.ask(OFFER, "deeper", n=i.get("n", 0) + 1))
    assert go(task("a", lambda t: again(t, {})), offers=offer(again))
    assert answers == [True, True, True, False] and "3 times in a row" in go.messages(M.TASK_REFUSED)[0].content


def test_the_number_of_requests_is_limited(go):
    answers = []
    assert go(task("a", lambda t: answers.extend(t.ask(OFFER, "x", n=i) for i in range(MAX_REQUESTS + 2))), offers=offer())
    assert answers == [True] * MAX_REQUESTS + [False] * 2 and len(go.run.steps) == 1 + MAX_REQUESTS


def test_two_agents_cannot_send_the_same_work_back_and_forth(go):
    answers = []
    assert go(task("a", lambda t: answers.append(t.ask(OFFER, "x", n=1))), offers=offer(lambda t, i: answers.append(t.ask(OFFER, "you do it", n=1))))
    assert answers == [True, False] and "already asked for by 'a'" in go.messages(M.TASK_REFUSED)[0].content


def test_a_request_that_would_wait_for_itself_is_refused(go):
    answers = []
    assert go(task("a", lambda t: answers.append(t.ask(OFFER, "x"))), task("late", needs=("a",)), offers=offer(needs=("late",)))
    assert answers == [False] and "wait for each other" in go.messages(M.TASK_REFUSED)[0].content and go.run.step("late").status == S.DONE


def test_requested_work_is_continued_after_an_interruption(go):
    ran, ok = [], []

    def work(t, i):
        ran.append(i)
        if not ok:
            raise ConfigurationError("closed")
    parent = task("a", lambda t: (ran.append("a"), t.ask(OFFER, "x", n=7)))
    with pytest.raises(ConfigurationError):
        go(parent, task("z", needs=("a",)), offers=offer(work))
    ok.append(1)
    run = go.ctx.agents.get(go.run.id)
    assert run.step("z").status == S.BLOCKED
    assert go(parent, task("z", needs=("a",)), offers=offer(work), run=run)
    assert ran == ["a", {"n": 7}, {"n": 7}] and run.step("z").status == S.DONE


def test_waiting_for_a_task_that_may_fail(go):
    ts = check([task("b", after=("a",)), task("a")])
    assert [t.key for t in ts] == ["a", "b"] and [t.key for t in ready(ts, {"a": S.PENDING, "b": S.PENDING})] == ["a"]
    assert [t.key for t in ready(ts, {"a": S.FAILED, "b": S.PENDING})] == ["b"] and ready(ts, {"a": S.RUNNING, "b": S.PENDING}) == []


# ---------------------------------------------------------------- versions of the shared context
def give(n):
    def work(t):
        t.run.strategy = StrategyReport(asked=n)
    return work


def test_a_changed_basis_repeats_the_reader_and_the_same_one_does_not(go):
    seen = []
    reader = task("b", lambda t: seen.append(t.run.strategy.asked), WORKFLOW, needs=("a",), reads=("strategy",))
    assert go(task("a", give(1), gives=("strategy",)), reader)
    run = go.run
    assert run.step("b").read == {"strategy": 1}
    for value, expected in ((1, [1]), (2, [1, 2])):
        run.step("a").status = S.PENDING
        assert go(task("a", give(value), gives=("strategy",)), reader, run=run) and seen == expected
    assert run.step("b").read == {"strategy": 2} and [(c.key, c.version, c.agent) for c in go.ctx.agents.context(run.id)] == [("strategy", 1, CONFIGURATION), ("strategy", 2, CONFIGURATION)]
    assert "changed after it" in go.messages(M.RETRY_REQUESTED)[0].content


def test_a_writing_task_is_marked_and_never_repeated(go):
    ran = []
    writer = task("w", lambda t: ran.append(1), EXECUTION, needs=("a",), reads=("strategy",), may=frozenset({P.TEST_DATA}))
    assert go(task("a", give(1), gives=("strategy",)), writer)
    go.run.step("a").status = S.PENDING
    assert go(task("a", give(2), gives=("strategy",)), writer, run=go.run)
    assert ran == [1] and go.run.step("w").status == S.DONE and go.run.step("w").outdated == ["test strategy"]


def test_repeating_ends(go):
    ran, reader = [], None
    reader = task("b", lambda t: ran.append(1), WORKFLOW, needs=("a",), reads=("strategy",))
    run = None
    for i in range(MAX_REPEATS + 3):
        if run:
            run.step("a").status = S.PENDING
        go(task("a", give(i), gives=("strategy",)), reader, run=run)
        run = go.run
    assert len(ran) == MAX_REPEATS and run.step("b").outdated == ["test strategy"]


def test_a_task_cannot_use_what_it_did_not_declare(go):
    with pytest.raises(RuntimeError, match="uses 'strategy' without declaring it"):
        go(task("a", lambda t: t.run.strategy))


def test_a_new_inspection_repeats_what_was_built_on_the_old_one(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    run = ctx.agents.create(text=REVIEW, env_id=env.id, project_id=PROJECT)
    with monkeypatch.context() as m:
        m.setattr("pavs.services.agents.test_strategy.assess", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            ctx.agents.prepare(run.id)
    old = ctx.agents.get(run.id)
    monkeypatch.setattr(ctx.inspection, "load", lambda i, real=ctx.inspection.load: None if i == old.snapshot_id else real(i))       # deleted by a person
    new = ctx.agents.resume(run.id)
    assert new.snapshot_id != old.snapshot_id and new.status == RunStatus.AWAITING_APPROVAL
    assert {s.key: s.attempts for s in new.steps if s.key in ("inspect", "rules", "configuration", "workflow")} == dict.fromkeys(("inspect", "rules", "configuration", "workflow"), 2)
    assert set(new.methods) == {c.id for c in ctx.agents.plan(new).cases}


# ---------------------------------------------------------------- the test strategy
def strategy(run):
    return {s.requirement_label: s for s in run.strategy.requirements}


def test_risk_and_gaps_come_from_fixed_rules(world):  # noqa: F811
    ctx, _app, env = world()
    run = plan(ctx, env, REVIEW + SKIP + "REQ-3: The role internal_reviewer cannot delete Work Items.\nREQ-4: The role nobody_here must exist.\nREQ-5: The system must be friendly.\n"
               "REQ-6: The role project_admin must exist.\n")
    s = strategy(run)
    assert {k: v.risk for k, v in s.items()} == {"REQ-1": "medium", "REQ-2": "high", "REQ-3": "high", "REQ-4": "high", "REQ-5": "medium", "REQ-6": "low"}
    assert [x.risk for x in run.strategy.requirements] == ["high"] * 3 + ["medium"] * 2 + ["low"]
    assert any("nobody_here" in w for w in s["REQ-4"].why) and "Only the refusal is tested" in s["REQ-3"].gaps[0] and "No automatic check" in s["REQ-5"].gaps[0] and not s["REQ-6"].gaps
    assert [m.receiver for m in ctx.agents.messages(run.id) if m.type == M.FINDING_CREATED] == [STRATEGY]
    assert [c for c in ctx.agents.plan(run).cases if c.origin == TestOrigin.AI_PROPOSED] == []           # a gap is named, never closed by itself


def test_a_model_may_close_gaps_and_the_new_checks_are_matched_by_the_right_agents(setup):  # noqa: F811
    ctx, env, p, model = setup()
    ctx.llm.assign(ANALYST, "")
    ctx.llm.assign(STRATEGY, RUN_PROVIDER)
    run = ctx.agents.prepare(ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT, provider_id=p.id).id)
    assert run.step("analyst").status == S.SKIPPED and "without AI" in run.step("analyst").detail
    assert [c.agent for c in ctx.agents.calls(run.id)] == [STRATEGY] and "<gaps>" in model.requests[0]["messages"][1]["content"]
    new = [c for c in ctx.agents.plan(run).cases if c.origin == TestOrigin.AI_PROPOSED]
    assert len(new) == 1 and not new[0].will_run and new[0].rationale.startswith("Test strategy: ") and new[0].id in run.methods
    assert [(s.key, s.agent, s.asked_by) for s in run.steps if s.asked_by] == [("scenarios-1", WORKFLOW, "strategy"), ("match-1", CONFIGURATION, "strategy")]
    assert run.strategy.proposed == 1 and not strategy(run)["REQ-2"].gaps
    assert [c.version for c in ctx.agents.context(run.id) if c.key == "plan"] == [1, 2] and all(not s.outdated for s in run.steps)
    run.step("strategy").status, run.status = S.PENDING, RunStatus.FAILED
    ctx.agents.repo.save(run)
    run = ctx.agents.resume(run.id)
    assert len(model.requests) == 1 and len([c for c in ctx.agents.plan(run).cases if c.origin == TestOrigin.AI_PROPOSED]) == 1       # not paid twice, not doubled
    assert run.step("match-1").attempts == 1 and (run.strategy.asked, run.strategy.proposed) == (1, 1) and set(run.methods) == {c.id for c in ctx.agents.plan(run).cases}


def test_the_strategy_asks_no_model_unless_somebody_chose_that(setup):  # noqa: F811
    ctx, env, p, _model = setup()
    run = ctx.agents.prepare(ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT, provider_id=p.id).id)
    assert {c.agent for c in ctx.agents.calls(run.id)} == {ANALYST} and run.strategy.asked == 0


# ---------------------------------------------------------------- a model per agent, and the cost
def test_each_agent_uses_its_own_model_and_a_run_keeps_its_choice(setup):  # noqa: F811
    ctx, env, p, model = setup()
    q = ctx.llm.save(p.model_copy(update={"id": "second", "name": "Other", "model": "m2", "price_in": 2.0, "price_out": 10.0, "currency": "EUR"}), "key-999999", consent=True)
    ctx.llm.assign(ANALYST, q.id)
    ctx.llm.assign(DEFECTS, "")
    run = ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT, provider_id=p.id)
    ctx.llm.assign(ANALYST, "")
    ctx.agents.prepare(run.id)
    call = ctx.agents.calls(run.id)[0]
    assert model.requests[0]["model"] == "m2" and (call.provider, call.currency) == ("Other", "EUR") and call.cost == pytest.approx((100 * 2 + 20 * 10) / 1e6)
    ctx.agents.ask(run.id, "Why?")
    u = ctx.agents.usage(run.id)
    assert model.requests[-1]["model"] == "m1" and u.cost == {"EUR": pytest.approx(0.0004)} and u.without_price == 1 and u.cost_text == "0.0004 EUR (without 1 call(s) that have no price)"
    assert ctx.agents.models_text(run) == {ANALYST: "Other (m2)", ORCHESTRATOR: "Fake (m1)"}
    run = ctx.agents.get(run.id)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    run = ctx.agents.execute(run.id)
    from pavs.domain.evidence import Basis, Defect
    run.defects = [Defect(id="D1", kind=DefectKind.WRONG, severity="low", title="t", cause="c", basis=Basis.OPEN)]
    ctx.agents.repo.save(run)
    with pytest.raises(ConfigurationError, match="set to work without AI"):
        ctx.agents.explain(run.id)


def test_without_a_provider_for_the_run_no_agent_uses_ai(setup):  # noqa: F811
    ctx, env, p, model = setup()
    ctx.llm.assign(STRATEGY, p.id)
    ctx.agents.prepare(ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT).id)
    assert model.requests == []


def test_an_assignment_needs_a_usable_provider_and_the_right_role(setup):  # noqa: F811
    ctx, env, p, _model = setup()
    q = ctx.llm.save(p.model_copy(update={"id": "second", "name": "Other", "base_url": "https://b.test/v1"}))
    with pytest.raises(ConfigurationError, match="has not been confirmed"):
        ctx.llm.assign(ANALYST, q.id)
    with pytest.raises(ConfigurationError, match="uses no model"):
        ctx.llm.assign(EXECUTION, p.id)
    ctx.llm.assign(ANALYST, p.id)
    ctx.llm.delete(p.id)
    r = ctx.llm.save(q.model_copy(update={"id": "third", "name": "Third"}), consent=True)
    with pytest.raises(ConfigurationError, match="no longer configured"):
        ctx.agents.create(text=REQS, provider_id=r.id)                   # not silently somebody else
    ctx.roles.set_role(AppRole.VIEWER)
    with pytest.raises(RoleDenied):
        ctx.llm.assign(ANALYST, "")


# ---------------------------------------------------------------- scripts and the REST API
TEXT = REVIEW + SKIP + "REQ-5: The role internal_reviewer cannot read Work Items.\nREQ-7: Requirement work items must have a field called Sparkle.\n"


def full(ctx, env, text=TEXT, **kw):
    run = ctx.agents.prepare(ctx.agents.create(text=text, env_id=env.id, project_id=PROJECT, **(dict(scripts=True, api=True) | kw)).id)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    return ctx.agents.execute(run.id)


def test_scripts_and_api_join_the_one_verdict_and_change_nothing(world, tmp_path):  # noqa: F811
    ctx, app, env = world()
    folder = tmp_path / "scripts"
    folder.mkdir()
    (folder / "broken.vm").write_text("#if($x)\nhello\n", encoding="utf-8")
    seen = []
    ctx.connections.session(env.id).transport.recorder.listeners.append(seen.append)
    run = full(ctx, env, script_folder=str(folder))
    rec = ctx.agents.record(run)
    by = {r.check_id.split(":")[0]: r for r in rec.results}
    assert by["V01"].status == TestStatus.FAIL and any("broken.vm" in e for e in by["V01"].evidence)
    assert [by[k].status for k in ("A01", "A02", "A03", "A05")] == [TestStatus.PASS] * 4 and by["A04"].status == TestStatus.FAIL       # the reviewer really can read
    assert rec.verdict == run.verdict == "FAILED" and {x.method for x in seen if x.provider == "rest"} == {"GET"} and nothing_left(ctx, app, env)
    d = next(d for d in run.defects if by["A04"].check_id in d.results)
    assert by["A04"].check_id.split(":")[1] in d.results and len([x for x in run.defects if "REQ-5" in x.requirements]) == 1         # one cause, one defect
    assert next(x for x in run.defects if "V01" in x.results).kind == DefectKind.SCRIPT
    assert "test-token-tester" not in "\n".join(ctx.db._conn.iterdump())
    assert run.step("api").status == run.step("scripts").status == S.DONE and [m.receiver for m in ctx.agents.messages(run.id) if m.sender == SCRIPTS and m.type == M.FINDING_CREATED] == [DEFECTS]


def test_each_identity_has_its_own_connection(world):  # noqa: F811
    ctx, _app, env = world()
    ctx.connections.session(env.id).transport._client.cookies.set("JSESSIONID", "admin-session")
    sent = []
    ctx.connections.session(env.id).transport.recorder.listeners.append(lambda x: sent.append(x))
    api = ApiTester(ctx.connections.session(env.id), PROJECT, None, {})
    api.run([], {})
    first = next(x for x in sent if x.url.endswith(f"/projects/{PROJECT}"))
    assert not {"cookie", "authorization"} & {k.lower() for k in first.request_headers}


@pytest.mark.parametrize("answer,status", [(httpx.Response(200, json={"data": {}}), TestStatus.FAIL), (httpx.Response(302, headers={"Location": "/login"}), TestStatus.PARTIAL_PASS),
                                           (httpx.Response(200, html="<form>sign in</form>"), TestStatus.PARTIAL_PASS)])
def test_an_open_api_is_a_failure_and_a_sign_in_page_is_not(world, monkeypatch, answer, status):  # noqa: F811
    ctx, _app, env = world()
    monkeypatch.setattr(ApiTester, "_get", lambda self, *a, **k: answer)
    found, _notes = ApiTester(ctx.connections.session(env.id), PROJECT, None, {}).run([], {})
    assert next(r for r in found if r.check_id == "A01").status == status


def test_a_token_of_somebody_else_is_noticed(world):  # noqa: F811
    ctx, _app, env = world()
    ctx.environments.set_test_account(env.id, "internal_reviewer", "tester1", "test-token-dev")
    run = full(ctx, env, "REQ-1: The role project_admin must exist.\n", scripts=False)
    r = next(r for r in ctx.agents.record(run).results if r.check_id == "A03:tester1")
    assert r.status == TestStatus.FAIL and "dev1" in r.actual and run.defects[0].kind == DefectKind.TEST


def test_without_a_rest_sign_in_the_api_tests_are_blocked_and_the_rest_runs(world):  # noqa: F811
    ctx, _app, env = world(token="", accounts=False)
    run = full(ctx, env, "REQ-1: The role project_admin must exist.\n", scripts=False)
    rec = ctx.agents.record(run)
    assert run.status == RunStatus.COMPLETED and [(r.check_id, r.status) for r in rec.results if r.group == "API"] == [("A00", TestStatus.BLOCKED)] and rec.verdict == "PASSED WITH GAPS"


def test_a_second_reading_never_changes_a_result(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    text = "REQ-7: Requirement work items must have a field called Sparkle.\n"
    run = full(ctx, env, text, scripts=False)
    assert [(s.agrees, s.second[:4]) for s in run.second] == [(True, "SOAP")] and run.step("second-reading-1").agent == API
    monkeypatch.setattr("pavs.services.agents.read_again", lambda *a: (True, "it is there"))
    run = full(ctx, env, text, scripts=False)
    rec = ctx.agents.record(run)
    assert run.second[0].agrees is False and run.verdict == "FAILED" and next(r for r in rec.results if r.requirement_label == "REQ-7").status == TestStatus.FAIL
    m = next(m for m in ctx.agents.messages(run.id) if m.type == M.CONFLICT_DETECTED)
    assert (m.sender, m.receiver, m.evidence) == (API, CONFIGURATION, [f"check {run.second[0].check_id}"])
    assert any("Two readings differ" in e.message for e in ctx.agents.events(run.id))


def test_nothing_new_happens_unless_it_was_chosen(world):  # noqa: F811
    ctx, _app, env = world()
    run = full(ctx, env, scripts=False, api=False)
    assert not {"scripts", "api", "second-reading-1"} & {s.key for s in run.steps} and run.scripts is run.api is None and not run.second
    assert {r.group for r in ctx.agents.record(run).results} == {"Requirements"}
    with pytest.raises(ConfigurationError, match="environment and a project"):
        ctx.agents.create(text=REVIEW, api=True)
    with pytest.raises(ConfigurationError, match="does not exist"):
        ctx.agents.create(text=REVIEW, env_id=env.id, project_id=PROJECT, scripts=True, script_folder="Z:/no/such")


def test_the_api_agent_works_beside_the_browser(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    from pavs.domain.browser import UiInspection
    meet = threading.Barrier(2, timeout=20)
    monkeypatch.setattr(ctx.agents.browser, "inspect", lambda *a, **k: (meet.wait(), UiInspection())[1])
    monkeypatch.setattr(ctx.testing, "test_api", lambda *a, real=ctx.testing.test_api, **k: (meet.wait(), real(*a, **k))[1])
    run = full(ctx, env, scripts=False, pages="AD-1")
    assert run.status == RunStatus.COMPLETED and run.step("browser").status == run.step("api").status == S.DONE


# ---------------------------------------------------------------- the page and the report
def test_page_and_report_show_what_was_recorded(world, tmp_path):  # noqa: F811
    from PySide6 import QtWidgets
    from pavs.ui.pages.agents import AgentsPage
    _qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    ctx, _app, env = world()
    run = full(ctx, env)
    page = AgentsPage(ctx)
    text = lambda t: [[t.item(r, c).text() if t.item(r, c) else "" for c in range(t.columnCount())] for r in range(t.rowCount())]  # noqa: E731
    assert {(r[1], r[7]) for r in text(page.cases)} == {("REQ-1", "medium"), ("REQ-2", "high"), ("REQ-5", "high"), ("REQ-7", "high")}
    assert [r[3] for r in text(page.messages)] == [m.type.value for m in ctx.agents.messages(run.id)] and len(text(page.versions)) == len(ctx.agents.context(run.id))
    assert "Risk: high" in page.analysis.toPlainText() and "read a second time" in page.config.toPlainText() and "Read, not run" in page.project.toPlainText()
    assert set(page.models) == {a.name for a in AGENTS if a.uses_ai} and page.models[STRATEGY].currentData() == "" and page.models[ANALYST].currentData() == RUN_PROVIDER
    page.models[ANALYST].setCurrentIndex(page.models[ANALYST].findData(""))
    assert ctx.llm.assignments()[ANALYST] == ""
    page.env_box.setCurrentIndex(0)
    assert not page.api.isEnabled() and not page.scripts.isEnabled()
    html = ctx.agents.export(run.id, tmp_path / "r.html").read_text(encoding="utf-8")
    assert all(x in html for x in ("Test strategy", "Failed checks, read a second time", "Messages between the agents", "The REST API demands a sign-in"))
    data = json.loads(ctx.agents.export(run.id, tmp_path / "r.json").read_text(encoding="utf-8"))
    assert len(data["messages"]) == len(ctx.agents.messages(run.id)) and data["context"] and data["strategy"]["requirements"] and data["second_readings"]


def test_the_provider_dialog_takes_both_prices_or_none(setup):  # noqa: F811
    from PySide6 import QtWidgets
    from pavs.ui.dialogs.provider_dialog import ProviderDialog
    _qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    ctx, _env, p, _model = setup()
    d = ProviderDialog(ctx)
    d.price_in.setText("0,5")
    assert d._collect() is None and "both prices" in d.status.text()
    d.price_out.setText("4")
    d._save()
    got = ctx.llm.get(p.id)
    assert (got.price_in, got.price_out, got.currency) == (0.5, 4.0, "USD") and d.price_in.text() == "0.5"


def test_the_plan_tells_the_person_and_a_moved_configuration_is_named(world, monkeypatch):  # noqa: F811
    ctx, _app, env = world()
    run = plan(ctx, env, REVIEW, mode=ExecutionMode.INSPECT)
    assert [(m.sender, m.receiver) for m in ctx.agents.messages(run.id) if m.type == M.APPROVAL_REQUIRED] == [(ORCHESTRATOR, YOU)]
    monkeypatch.setattr("pavs.services.agents._changes", lambda a, b: ["Fields: added severity"])
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    ctx.agents.execute(run.id)
    assert any(e.kind == EventKind.SYSTEM and "changed between the plan and this run: Fields: added severity" in e.message for e in ctx.agents.events(run.id))

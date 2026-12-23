"""Stage 4: workflow scenarios, controlled test execution on temporary Work Items, its approval and its cleanup (mock server)."""
import os
import time

import httpx
import pytest

from mock_polarion import PROFILES, MockPolarion
from mock_polarion.repo_fixture import FILES, project_root
from mock_polarion.workitems import SEED
from pavs.app import build_context
from pavs.domain.agents import ExecutionMode, RunStatus, StepStatus
from pavs.domain.enums import EnvironmentKind, TestStatus as S
from pavs.domain.errors import ConfigurationError, ServerExcluded, TransportError
from pavs.domain.workflow import ScenarioKind as K
from pavs.engines.testing import scenarios as engine
from pavs.infra.vault import MemoryBackend
from pavs.services.agents import RunCancelled
from pavs.services.roles import AppRole, RoleDenied

URL, PROJECT = "https://mock.test/polarion", "acme_demo"
SEED_IDS = {p: sorted(i["id"] for i in items) for p, items in SEED.items()}
REVIEW = "REQ-1: Requirement work items can move from Draft to Reviewed.\n"
SKIP = "REQ-2: Requirement work items cannot move from Draft to Approved.\n"


def workflow(conditions="", required="", functions="", signature=""):
    """A workflow for test cases with one demanding action."""
    wrap = lambda tag, x: f"<{tag}>{x}</{tag}>" if x else ""  # noqa: E731
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<workflow initial-action="init" initial-status="open" prototype="WorkItem">
    <transitions><transition action="finish" from="open" to="done"/></transitions>
    <actions><action id="init" name="Init"/>
        <action id="finish" name="Finish">{wrap("required", required)}{wrap("conditions", conditions)}{wrap("functions", functions)}{signature}</action></actions>
</workflow>"""


def cond(name, **params):
    return f'<condition name="{name}">' + "".join(f'<param name="{k.replace("_", ".")}" value="{v}"/>' for k, v in params.items()) + "</condition>"


FINISH = "REQ-3: Test Case work items can move from Open to Done.\n"


@pytest.fixture
def world(tmp_path, monkeypatch):
    made = []

    def make(wf="", kind=EnvironmentKind.DEVELOPMENT, approve=True, accounts=True, profile="2606", token="test-token-admin"):
        if wf:
            monkeypatch.setitem(FILES, f"{project_root(PROJECT)}/tracker/workflow/testcase-workflow.xml", wf)
        app = MockPolarion(PROFILES[profile])
        ctx = build_context(db_path=tmp_path / "w.sqlite3", vault_backend=MemoryBackend(), http_transport=httpx.WSGITransport(app=app), log_to_file=False)
        made.append(ctx)
        env = ctx.connections.quick_connect(URL, "admin", "admin-test-pw", token=token).environment
        if kind != EnvironmentKind.DEVELOPMENT:
            env = ctx.environments.save(env.model_copy(update={"kind": kind}))
            ctx.connections.connect(env)
        if approve:
            ctx.environments.allow_writes_in(env.id, PROJECT, "tester")
        if accounts:
            ctx.environments.set_test_account(env.id, "internal_reviewer", "tester1", "test-token-tester")
        return ctx, app, ctx.environments.get(env.id)
    yield make
    for c in made:
        c.close()


def plan(ctx, env, text, mode=ExecutionMode.CONTROLLED):
    return ctx.agents.prepare(ctx.agents.create(text=text, env_id=env.id, project_id=PROJECT, mode=mode).id)


def run_all(ctx, run, **kw):
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases}, **kw)
    return ctx.agents.execute(run.id, confirmation=kw.get("confirmation"))


def outcome(ctx, run):
    """{scenario kind: result}, for scenarios with a line of their own and for those that decide a check."""
    got = {r.check_id: r for r in ctx.agents.record(run).results}
    return {s.kind: got.get(s.id) or next(got[c] for c in s.decides) for s in run.scenarios}


def nothing_left(ctx, app, env):
    return {p: sorted(d) for p, d in app.store.items.items()} == SEED_IDS and not ctx.testing.leftover_artifacts(env.id)


# ---------------------------------------------------------------- the plan
def test_scenarios_come_from_the_requirement_and_the_workflow(world):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW + SKIP + "REQ-4: The role internal_reviewer cannot delete Work Items.\n")
    assert [s.kind for s in run.scenarios] == [K.MISSING_FIELD, K.BLOCKED_TRANSITION, K.ALLOWED, K.PERMISSION]          # refused ones first
    miss, skip, ok, perm = run.scenarios
    assert (miss.field, miss.action, miss.from_status, miss.required_fields, miss.decides) == ("reviewer", "review", "draft", [], [])
    assert skip.try_actions == ["approve"] and skip.decides and skip.requirements == ["REQ-2"]
    assert (ok.to_status, ok.required_fields) == ("reviewed", ["reviewer"]) and ok.decides == miss.case_ids
    assert perm.title.endswith("role 'internal_reviewer'") and not perm.why_not
    assert run.status == RunStatus.AWAITING_APPROVAL and not app.store.writes


def test_what_cannot_be_prepared_is_named_before_the_run(world):
    ctx, _, env = world(workflow(cond("PolarionScriptCondition", script="check.js") + cond("ApprovalState")), accounts=False)
    run = plan(ctx, env, FINISH + "REQ-4: The role internal_reviewer cannot delete Work Items.\n")
    ok, perm = run.scenarios
    assert ok.conditions == ["PolarionScriptCondition (check.js)", "ApprovalState"] and not ok.why_not
    assert "no test account" in perm.why_not and perm.items == 0


def test_a_signature_is_never_given(world):
    ctx, app, env = world(workflow(signature='<signatures><signature-policy name="two_eyes"/></signatures>'))
    run = plan(ctx, env, FINISH)
    assert "electronic signature" in run.scenarios[0].why_not
    with pytest.raises(ConfigurationError, match="None of the ticked checks"):
        run_all(ctx, run)
    assert not app.store.writes


def test_a_requirement_about_a_demanded_field_brings_its_own_counter_test(world):
    ctx, app, env = world()
    run = run_all(ctx, plan(ctx, env, "REQ-5: The review action requires the field Reviewer for Requirement work items."))
    assert [(s.kind, bool(s.decides)) for s in run.scenarios] == [(K.MISSING_FIELD, True), (K.ALLOWED, False)]
    got = outcome(ctx, run)
    assert got[K.MISSING_FIELD].group == "Requirements" and got[K.MISSING_FIELD].status == S.PASS and got[K.ALLOWED].status == S.PASS
    assert nothing_left(ctx, app, env)


# ---------------------------------------------------------------- the run
def test_refused_first_then_allowed_then_everything_is_deleted(world):
    ctx, app, env = world()
    run = run_all(ctx, plan(ctx, env, REVIEW + SKIP))
    got = outcome(ctx, run)
    assert {k: r.status for k, r in got.items()} == {K.MISSING_FIELD: S.PASS, K.BLOCKED_TRANSITION: S.PASS, K.ALLOWED: S.PASS}
    assert "required field 'reviewer'" in got[K.MISSING_FIELD].actual and got[K.MISSING_FIELD].group == engine.GROUP
    assert "still in 'draft'" in got[K.BLOCKED_TRANSITION].actual and any("Tried 'approve': refused" in e for e in got[K.BLOCKED_TRANSITION].evidence)
    assert run.verdict == "PASSED" and run.status == RunStatus.COMPLETED and run.step("execute").writes
    assert {p for _, _, p, _ in app.store.writes} == {PROJECT} and nothing_left(ctx, app, env)
    assert any(e.message.startswith("Clean-up: 3 created, all removed") for e in ctx.agents.events(run.id))
    assert next(a for a in run.areas if a.area == "Workflow").requirement_results == {"pass": 3}


def test_read_only_mode_shows_the_scenarios_and_never_writes(world):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW + SKIP, ExecutionMode.INSPECT)
    assert len(run.scenarios) == 3 and "only tried in the mode" in run.step("workflow").detail
    assert "none: this mode only reads" in dict(ctx.agents.approval_text(run, set(), False))["Impact on Polarion"]
    run = run_all(ctx, run)
    assert run.status == RunStatus.COMPLETED and not app.store.writes and not run.approvals[-1].scenario_ids
    assert not run.step("execute").writes and all(r.group == "Requirements" for r in ctx.agents.record(run).results)


def test_a_rule_the_server_does_not_enforce_fails(world):
    ctx, app, env = world()
    app.store.ignore_required.add("reviewer")
    run = run_all(ctx, plan(ctx, env, REVIEW))
    got = outcome(ctx, run)
    assert got[K.MISSING_FIELD].status == S.FAIL and "accepted it" in got[K.MISSING_FIELD].actual and got[K.ALLOWED].status == S.PASS
    assert run.verdict == "FAILED" and "accepted it" in " ".join(next(a for a in run.areas if a.area == "Workflow").differences)


def test_a_forbidden_transition_that_works_fails(world):
    ctx, app, env = world()
    run = run_all(ctx, plan(ctx, env, "REQ-6: Requirement work items cannot move from Reviewed to Draft."))
    r = outcome(ctx, run)[K.BLOCKED_TRANSITION]
    assert r.status == S.FAIL and "is possible with the action 'rework'" in r.actual and nothing_left(ctx, app, env)


def test_a_refusal_for_an_unknown_reason_is_not_a_pass(world):
    ctx, app, env = world(workflow(cond("PolarionScriptCondition", script="check.js"), required='<field name="severity"/>'))
    run = run_all(ctx, plan(ctx, env, FINISH))
    got = outcome(ctx, run)
    assert got[K.MISSING_FIELD].status == S.PARTIAL_PASS and "another reason" in got[K.MISSING_FIELD].evidence[-1]
    ok = got[K.ALLOWED]                                 # the configuration allows it, the attempt could not decide
    assert next(a for a in ctx.agents.record(run).attempts if a.check_id == run.scenarios[-1].id).status == S.BLOCKED
    assert ok.status == S.PARTIAL_PASS and any("check.js" in e and "by hand" in e for e in ok.evidence)
    assert run.verdict == "PASSED WITH GAPS" and nothing_left(ctx, app, env)


def test_a_server_error_is_no_refusal(world, monkeypatch):
    ctx, app, env = world()
    real = app.store.patch
    monkeypatch.setattr(app.store, "patch", lambda p, ref, body, q, u: (500, {"errors": [{"title": "Internal", "detail": "boom"}]}) if q.get("workflowAction") else real(p, ref, body, q, u))
    got = outcome(ctx, run_all(ctx, plan(ctx, env, REVIEW + SKIP)))
    assert got[K.MISSING_FIELD].status == S.BLOCKED and got[K.BLOCKED_TRANSITION].status == S.PARTIAL_PASS      # the latter rests on the configuration


def test_a_field_the_server_fills_itself_cannot_be_left_out(world):
    ctx, app, env = world()
    app.store.defaults["reviewer"] = {"data": {"type": "users", "id": "admin"}}
    r = outcome(ctx, run_all(ctx, plan(ctx, env, REVIEW)))[K.MISSING_FIELD]
    assert r.status == S.BLOCKED and "filled as soon as" in r.actual


def test_a_condition_on_a_stored_field_is_prepared_before_the_action(world):
    ctx, app, env = world()
    run = run_all(ctx, plan(ctx, env, "REQ-7: Requirement work items can move from Reviewed to Approved."))
    got = outcome(ctx, run)
    assert run.scenarios[1].prefill == ["reviewer"] and {k: r.status for k, r in got.items()} == {K.MISSING_FIELD: S.PASS, K.ALLOWED: S.PASS}
    assert "SetFieldValue" in " ".join(got[K.ALLOWED].evidence) and nothing_left(ctx, app, env)


def test_required_links_and_the_status_of_linked_items(world):
    wf = workflow(cond("LinkedWorkItem", link_role="verifies", target_work_item_type="requirement") + cond("LinkedWorkItemsStatus", link_roles="verifies", valid_states="approved,reviewed"))
    ctx, app, env = world(wf)
    run = plan(ctx, env, FINISH)
    miss, wrong, ok = run.scenarios
    assert (miss.kind, wrong.kind, ok.kind) == (K.MISSING_LINK, K.WRONG_LINK_STATUS, K.ALLOWED)
    assert not miss.links and wrong.links[-1].other_status == "draft" and (ok.links[0].other_type, ok.links[0].other_status in ("approved", "reviewed")) == ("requirement", True)
    run = run_all(ctx, run)
    got = outcome(ctx, run)
    assert {r.status for r in got.values()} == {S.PASS} and "worked on another test Work Item" in got[K.MISSING_LINK].evidence[-1]
    assert "not allowed" in got[K.WRONG_LINK_STATUS].actual
    assert any("--verifies-->" in e for e in got[K.WRONG_LINK_STATUS].evidence) and nothing_left(ctx, app, env)


def test_a_required_link_field_and_a_back_link(world):
    """'linkedWorkItems' as a required field, and a link that has to start at the other Work Item."""
    ctx, app, env = world(workflow(cond("LinkedWorkItem", link_role="relates_to", backlink="true"), required='<field name="linkedWorkItems"/>'))
    run = plan(ctx, env, FINISH)
    assert [n.back for n in run.scenarios[-1].links] == [False, True] and len(run.scenarios) == 3
    got = outcome(ctx, run_all(ctx, run))
    assert got[K.ALLOWED].status == S.PASS and nothing_left(ctx, app, env)


def test_permissions_are_tried_as_the_test_account(world):
    ctx, app, env = world()
    run = run_all(ctx, plan(ctx, env, "REQ-4: The role internal_reviewer cannot delete Work Items.\n"))
    r = outcome(ctx, run)[K.PERMISSION]
    assert r.status == S.PASS and "really refused for 'tester1'" in r.actual and nothing_left(ctx, app, env)


@pytest.mark.parametrize("profile", ["2410", "2506", "2512"])
def test_other_releases(world, profile):
    ctx, app, env = world(profile=profile)
    if ctx.connections.session(env.id).rest is None:        # nothing is faked when test data cannot be created
        run = plan(ctx, env, REVIEW)
        assert all("REST API is not signed in" in s.why_not for s in run.scenarios)
        return
    run = run_all(ctx, plan(ctx, env, REVIEW + SKIP))
    assert {r.status for r in outcome(ctx, run).values()} == {S.PASS} and nothing_left(ctx, app, env)


# ---------------------------------------------------------------- the approval
def test_the_approval_says_what_will_happen(world):
    ctx, _, env = world(approve=False)
    run = plan(ctx, env, REVIEW + SKIP + "REQ-4: The role internal_reviewer cannot delete Work Items.\n")
    text = dict((k, v) for k, v in ctx.agents.approval_text(run, {c.id for c in ctx.agents.plan(run).cases}, False) if k)
    assert {"Server", "Project", "Account", "Objects", "Operation", "Expected impact", "Clean-up"} <= set(text)
    assert URL in text["Server"] and "NOT yet marked" in text["Project"] and "internal_reviewer=tester1" in text["Account"]
    assert "up to 4 new temporary" in text["Objects"] and "first 2 that must be refused" in text["Operation"]


def test_no_write_without_an_approved_project(world):
    ctx, app, env = world(approve=False)
    run = plan(ctx, env, REVIEW)
    with pytest.raises(ConfigurationError, match="not approved for test data"):
        run_all(ctx, run)
    assert ctx.agents.get(run.id).status == RunStatus.AWAITING_APPROVAL and not ctx.environments.get(env.id).test_projects
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases}, allow_project=True)
    ctx.environments.revoke_writes_in(env.id, PROJECT)                             # withdrawn between approval and run
    with pytest.raises(ConfigurationError, match="not approved for test data"):
        ctx.agents.execute(run.id)
    assert not app.store.writes
    ctx.environments.allow_writes_in(env.id, PROJECT, "t")
    assert ctx.agents.execute(run.id).status == RunStatus.COMPLETED


def test_production_needs_the_typed_name_for_approval_and_run(world):
    ctx, app, env = world(kind=EnvironmentKind.PRODUCTION)
    run = plan(ctx, env, REVIEW)
    ids = {c.id for c in ctx.agents.plan(run).cases}
    assert ctx.agents.needs_name(run) == env.name
    with pytest.raises(ConfigurationError, match="production environment"):
        ctx.agents.approve(run.id, ids)
    ctx.agents.approve(run.id, ids, confirmation=env.name)
    with pytest.raises(ConfigurationError, match="production environment"):
        ctx.agents.execute(run.id)
    assert not app.store.writes and ctx.agents.execute(run.id, confirmation=env.name).verdict == "PASSED"


def test_a_scenario_changed_after_the_approval_needs_a_new_one(world):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    run = ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    run.scenarios[-1].action = "approve"
    ctx.agents.repo.save(run)
    with pytest.raises(ConfigurationError, match="changed after"):
        ctx.agents.execute(run.id)
    assert not app.store.writes


def test_limits_and_roles(world, monkeypatch):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    monkeypatch.setattr("pavs.services.agents.MAX_ITEMS", 1)
    with pytest.raises(ConfigurationError, match="Untick some checks"):
        run_all(ctx, run)
    ctx.roles.set_role(AppRole.TESTER)
    with pytest.raises(RoleDenied):
        ctx.agents.create(text=REVIEW, env_id=env.id, project_id=PROJECT, mode=ExecutionMode.CONTROLLED)
    with pytest.raises(RoleDenied):
        run_all(ctx, run)
    with pytest.raises(ConfigurationError, match="need an environment"):
        ctx.roles.set_role(AppRole.ADMIN)
        ctx.agents.create(text=REVIEW, mode=ExecutionMode.CONTROLLED)
    assert not app.store.writes


def test_a_server_excluded_after_the_approval_is_not_touched(world):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    ctx.access.set_excluded(["mock.test"])
    with pytest.raises(ServerExcluded):
        ctx.agents.execute(run.id)
    assert not app.store.writes


# ---------------------------------------------------------------- interruptions and cleanup
def test_a_stop_cleans_up_and_is_never_repeated(world, monkeypatch):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW + SKIP)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    real = engine._run
    monkeypatch.setattr(engine, "_run", lambda *a: (real(*a), ctx.agents.cancel(run.id))[0])
    with pytest.raises(RunCancelled):
        ctx.agents.execute(run.id)
    run = ctx.agents.get(run.id)
    assert run.status == RunStatus.CANCELLED and run.step("execute").interrupted_write and nothing_left(ctx, app, env)
    assert any("were deleted" in e.message for e in ctx.agents.events(run.id))
    n = len(app.store.writes)
    with pytest.raises(ConfigurationError, match="not repeated automatically"):
        ctx.agents.resume(run.id)
    assert len(app.store.writes) == n


def test_what_cannot_be_deleted_is_reported_and_can_be_cleaned_up_later(world, monkeypatch):
    ctx, app, env = world()
    real = app.store.delete
    monkeypatch.setattr(app.store, "delete", lambda *a: (403, {"errors": [{"detail": "You do not have permission to delete"}]}))
    run = run_all(ctx, plan(ctx, env, REVIEW))
    left = ctx.agents.leftovers(run)
    assert len(left) == 2 and run.verdict == "FAILED"
    assert any("2 could not be removed" in e.message and left[0].ref in e.message for e in ctx.agents.events(run.id))
    monkeypatch.setattr(app.store, "delete", real)
    assert ctx.agents.cleanup(run.id)[:2] == (2, []) and nothing_left(ctx, app, env)


def test_a_problem_before_the_first_write_can_be_repeated(world, monkeypatch):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    real = ctx.inspection.inspect
    monkeypatch.setattr(ctx.inspection, "inspect", lambda *a, **k: (_ for _ in ()).throw(TransportError("no network")))
    with pytest.raises(TransportError):
        ctx.agents.execute(run.id)
    assert not ctx.agents.get(run.id).step("execute").writes and not app.store.writes
    monkeypatch.setattr(ctx.inspection, "inspect", real)
    assert ctx.agents.resume(run.id).verdict == "PASSED"


def test_items_made_by_the_workflow_itself_are_named_not_deleted(world):
    ctx, app, env = world(workflow(functions='<function name="CreateLinkedWorkItem"><param name="type" value="task"/></function>'))

    def script(project, it, action):
        app.store.items[project]["AD-900"] = {"id": "AD-900", "type": "task", "status": "open", "title": "Follow-up", "links": [], "comments": []}
        it["links"].append(("relates_to", "AD-900"))
    app.store.on_action = script
    run = plan(ctx, env, FINISH)
    assert "CreateLinkedWorkItem" in dict(ctx.agents.approval_text(run, {c.id for c in ctx.agents.plan(run).cases}, False))["Expected impact"]
    run = run_all(ctx, run)
    clean = next(r for r in ctx.agents.record(run).results if r.check_id == "B99")
    assert clean.status == S.PARTIAL_PASS and "AD-900" in " ".join(clean.evidence) and "AD-900" in app.store.items[PROJECT]
    assert any("AD-900" in e.message for e in ctx.agents.events(run.id))


def test_a_creation_without_an_answer_is_reported(world, monkeypatch):
    ctx, app, env = world()
    run = plan(ctx, env, REVIEW)
    real = httpx.WSGITransport.handle_request

    def lost(self, request):
        out = real(self, request)
        if request.method == "POST" and request.url.path.endswith("/workitems"):
            raise httpx.ReadTimeout("no answer", request=request)
        return out
    monkeypatch.setattr(httpx.WSGITransport, "handle_request", lost)
    run = run_all(ctx, run)
    clean = next(r for r in ctx.agents.record(run).results if r.check_id == "B99")
    assert clean.status == S.PARTIAL_PASS and "Search the project for this title" in " ".join(clean.evidence)
    assert outcome(ctx, run)[K.MISSING_FIELD].status == S.ERROR


# ---------------------------------------------------------------- the page
def test_page_in_controlled_mode(world, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    qt = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from pavs.ui.pages.agents import AgentsPage
    ctx, app, env = world(approve=False)
    page = AgentsPage(ctx)

    def wait():
        end = time.time() + 40
        while page._busy and time.time() < end:
            qt.processEvents()
            time.sleep(0.01)
        assert not page._busy
    page.text.setPlainText(REVIEW + SKIP + "REQ-8: The role project_admin can delete Work Items. REQ-9: The role internal_reviewer cannot delete Work Items.")
    page.mode_box.setCurrentIndex(1)
    page.project_box.setCurrentIndex(page.project_box.findData(PROJECT))
    page._start()
    wait()
    assert page.scenarios.rowCount() == 5 and page.scenarios.item(0, 4).text() == "not tried" and "must be refused" in page.scenarios.item(0, 0).text()
    monkeypatch.setattr(page, "_confirm", lambda rows: False)
    page._approve()
    assert not app.store.writes and not ctx.environments.get(env.id).test_projects          # Cancel changes nothing
    monkeypatch.setattr(page, "_confirm", lambda rows: True)
    monkeypatch.setattr(app.store, "delete", lambda *a: (403, {"errors": [{"detail": "no"}]}))
    page._approve()
    wait()
    assert page.run.status == RunStatus.COMPLETED, page.status.text()
    shown = {page.scenarios.item(i, 2).text(): (page.scenarios.item(i, 4).text().lower(), page.scenarios.item(i, 5).text()) for i in range(5)}
    assert [v[0] for v in shown.values()][:3] == ["pass"] * 3
    admin, reviewer = (next(v for k, v in shown.items() if role in k) for role in ("project_admin", "internal_reviewer"))
    assert admin[0] == "not tried" and "no test account" in admin[1]                       # although the configuration check itself has a result
    assert reviewer[0] == "pass" and "tester1" in reviewer[1]
    assert "still in project" in page.state.text() and page.btn_cleanup.isVisibleTo(page) and page.run.step("execute").status == StepStatus.DONE

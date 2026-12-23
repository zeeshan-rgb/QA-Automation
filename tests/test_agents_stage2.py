"""Polarion Discovery and Configuration Validation, on every supported release of the mock server."""
import httpx
import pytest

from tests.conftest import ADMIN_TOKEN, make_env
from tests.test_agents import PROJECT, REQS, setup  # noqa: F401  (fixture)
from pavs.app import build_context
from pavs.domain.agents import AgentRun, RunStatus, StepStatus
from pavs.domain.config import ConfigSnapshot, SectionResult, SectionStatus
from pavs.domain.enums import AuthMethod, ProviderKind as P, TestStatus as S
from pavs.domain.errors import ConfigurationError, PavsError
from pavs.domain.models import Credentials
from pavs.domain.requirements import UI_KINDS, CheckKind as K, CheckSpec, Expectation as E, Requirement, TestCase, Testability as T
from pavs.engines.agents.configuration import KIND_AREA, HEALTH_AREA, choose_methods, map_names, untested
from pavs.engines.agents.discovery import build_report
from pavs.engines.inspection import InspectionContext, InspectionEngine, check_permission
from pavs.engines.testing.executor import Executor
from pavs.engines.testing.health import CHECKS, run_health_checks
from pavs.engines.testing.methods import NEEDS
from pavs.engines.testing.view import ConfigView
from pavs.infra.vault import MemoryBackend
from pavs.polarion.connection import ConnectionManager
from pavs.services.agents import _changes

WI = "com.polarion.persistence.object.WorkItem."
SERVERS = [(name, providers) for name in ("2410-rest-off", "2410", "2506", "2512", "2606")
           for providers in ([P.REST, P.SOAP, P.SVN], [P.REST], [P.SOAP], [P.SVN])]


def case(kind, expect=E.PRESENT, rid="r1", **target):
    return TestCase(requirement_id=rid, title=kind.value, check=CheckSpec(kind=kind, target=target, expect=expect))


CASES = [case(K.ROLE_EXISTS, role="project_admin"), case(K.ROLE_ASSIGNED, role="project_admin", user="admin"),
         case(K.PERMISSION, E.DENIED, role="internal_reviewer", permission=WI + "modify"), case(K.PERMISSION, E.GRANTED, role="author", permission=WI + "modify"),
         case(K.PERMISSION, E.GRANTED, role="auditor", permission=WI + "modify"), case(K.TYPE_EXISTS, type="requirement"),
         case(K.FIELD_EXISTS, field="severity"), case(K.FIELD_REQUIRED, E.REQUIRED, field="severity", type="requirement"),
         case(K.FIELD_READ_ONLY, field="severity"), case(K.ENUM_CONTAINS, enum="priority", options=["High"]),
         case(K.STATUS_EXISTS, status="draft", type="requirement"), case(K.TRANSITION, E.ALLOWED, type="requirement", from_status="draft", to_status="reviewed"),
         case(K.ACTION_REQUIRES_FIELD, E.REQUIRED, type="requirement", action="review", field="reviewer"),
         case(K.LINK_ROLE_EXISTS, link_role="verifies"), case(K.DOCUMENT_TYPE_EXISTS, document_type="generic"),
         case(K.TRACEABILITY, from_type="testcase", to_type="requirement"), case(K.CUSTOM),
         case(K.UI_MENU_ENTRY, menu="above", entry="Parent Requirement"), case(K.UI_LINK_SHOWN, side="table", link_role="verifies"), case(K.UI_FIELD_SHOWN, field="severity")]


def inspect(mock_server, profile="2606", providers=(P.REST, P.SOAP, P.SVN)):
    env = make_env(auth_method=AuthMethod.TOKEN_AND_PASSWORD, providers_enabled=list(providers))
    s = ConnectionManager(http_transport=mock_server(profile)[1]).connect(env, Credentials(token=ADMIN_TOKEN.token, password="admin-test-pw"))
    return s, InspectionEngine().inspect(s, PROJECT)


# ---------------------------------------------------------------- the prediction and the engine agree
def test_every_kind_of_check_has_a_method_and_an_area():
    assert set(K) == {c.check.kind for c in CASES} == set(NEEDS) | {K.PERMISSION, K.FIELD_READ_ONLY, K.CUSTOM, *UI_KINDS} == set(KIND_AREA)
    assert {c.id for c in CHECKS} | {f"U0{i}" for i in range(1, 6)} == set(HEALTH_AREA)


@pytest.mark.parametrize("profile,providers", SERVERS)
def test_the_predicted_method_is_what_the_engine_does(mock_server, profile, providers):
    s, snap = inspect(mock_server, profile, providers)
    if s.soap is None and s.svn is None and s.rest is None:
        s.close()
        return
    view, soap = ConfigView(snap), s.soap is not None
    ictx = InspectionContext(session=s, project_id=PROJECT)
    ex = Executor(view, (lambda u, p: check_permission(ictx, u, p).granted) if soap else None, soap_available=soap)
    predicted = choose_methods(CASES, view, soap)
    for c in CASES:
        r, m = ex.run(c), predicted[c.id]
        assert (r.status == S.BLOCKED) == (m.testability == T.BLOCKED), (c.title, m, r.status, r.actual)
        assert (r.status == S.NOT_TESTABLE) == (m.testability == T.NOT_TESTABLE), (c.title, m, r.status)
        assert m.mechanism or m.detail
        if c.check.kind == K.PERMISSION and m.testability == T.EXECUTABLE:
            assert ("hasPermission" in m.mechanism) == ("hasPermission" in r.mechanism), (m, r.mechanism)
    s.close()


# ---------------------------------------------------------------- discovery
@pytest.mark.parametrize("profile,live", [("2410-rest-off", False), ("2410", False), ("2506", True), ("2512", True), ("2606", True)])
def test_discovery_reports_the_release_and_what_the_api_is_known_from(mock_server, profile, live):
    s, snap = inspect(mock_server, profile)
    d = build_report(s.profile, snap)
    assert d.release == profile[:4] and profile[:4] in d.adapter and d.signals
    assert ("own OpenAPI" in d.api) == live
    assert [a.area for a in d.areas] == [x.area for x in snap.sections]
    assert 0 < d.capabilities_usable <= d.capabilities_total == d.capabilities_usable + len(d.unavailable)
    assert bool(d.unavailable) == (profile[:4] in ("2410", "2506"))
    s.close()


def test_discovery_names_what_could_not_be_read_and_how_to_fix_it(mock_server):
    s, snap = inspect(mock_server, "2606", [P.REST])
    d = build_report(s.profile, snap)
    a = next(a for a in d.areas if a.area == "permissions")
    assert a.status == "unavailable" and a.found == 0 and "SVN" in a.gaps[0]
    s.close()


def test_an_unknown_project_or_an_empty_answer_is_not_a_finished_inspection(mock_server):
    s, snap = inspect(mock_server)
    d = build_report(s.profile, snap.model_copy(update={"project_id": "other"}))
    assert any("not in the list of projects" in w for w in d.warnings)
    empty = ConfigSnapshot(environment_id="e", project_id=PROJECT, release="2606", adapter="", sections=[SectionResult(area="roles", title="Roles", status=SectionStatus.ERROR)])
    with pytest.raises(ConfigurationError, match="Nothing could be read"):
        build_report(s.profile, empty)
    s.close()


def test_changes_skip_areas_that_were_read_differently(mock_server):
    s, old = inspect(mock_server)
    new = old.model_copy(deep=True)
    new.section("roles").items["roles"].pop(0)
    assert len(_changes(old, new)) == 1 and _changes(old, new)[0].startswith("Roles") and "removed roles" in _changes(old, new)[0]
    new.section("roles").status = SectionStatus.UNAVAILABLE
    assert _changes(old, new) == []
    s.close()


# ---------------------------------------------------------------- names
def test_names_are_found_or_get_a_suggestion_or_are_unknown(mock_server):
    s, snap = inspect(mock_server)
    cases = [case(K.ROLE_EXISTS, role="project_admn"), case(K.FIELD_EXISTS, field="Severity"), case(K.ROLE_EXISTS, role="zzz"), case(K.PERMISSION, E.GRANTED, role="author", permission=WI + "read"),
             case(K.ACTION_REQUIRES_FIELD, E.REQUIRED, type="requirement", action="review", field="reviewer"), case(K.ROLE_EXISTS, role="project_admn")]
    refs = {r.name: r for r in map_names(cases, ConfigView(snap))["r1"]}
    assert len(map_names(cases, ConfigView(snap))["r1"]) == len(refs)                  # a repeated name is listed once
    assert refs["project_admn"].in_snapshot is False and refs["project_admn"].suggestions == ["project_admin"]
    assert refs["Severity"].resolved_id == "severity" and refs["zzz"].suggestions == []
    assert refs["author"].in_snapshot and refs["review"].in_snapshot
    s.close()
    s, snap = inspect(mock_server, "2606", [P.REST])
    view = ConfigView(snap)
    if not view.has_data("workflow", "effective"):
        r = next(r for r in map_names([case(K.ACTION_REQUIRES_FIELD, E.REQUIRED, type="requirement", action="review", field="reviewer")], view)["r1"] if r.kind == "workflow action")
        assert r.in_snapshot is None                                                    # not read is not the same as missing
    s.close()


# ---------------------------------------------------------------- the three new health checks
def health(snap):
    return {r.check_id: r for r in run_health_checks(ConfigView(snap))}


def test_new_health_checks_find_their_problem(mock_server):
    s, snap = inspect(mock_server)
    assert [health(snap)[h].status for h in ("H15", "H16", "H17")] == [S.PASS] * 3
    rules = snap.section("permissions").items["rules"]
    own = next(r for r in rules if r["scope"] == "project")
    rules += [own | {"role": "ghost"}, own | {"role": "author"}, own | {"scope": "global", "role": "elsewhere"}, own | {"effect": "grant" if own["effect"] == "deny" else "deny"}]
    docs = snap.section("documents").items["documents"]
    docs.append(dict(docs[0]) | {"name": "Odd", "status": "nowhere"})
    h = health(snap)
    assert h["H15"].status == S.PARTIAL_PASS and len(h["H15"].evidence) == 1 and "'ghost'" in h["H15"].evidence[0]
    assert h["H16"].status == S.PARTIAL_PASS and own["permission"] in h["H16"].evidence[0]
    assert h["H17"].status in (S.FAIL, S.PARTIAL_PASS) and "'nowhere'" in h["H17"].evidence[0]
    s.close()


def test_a_document_status_is_only_an_error_when_the_list_of_its_type_was_read(mock_server):
    s, snap = inspect(mock_server)
    sec = snap.section("documents")
    sec.items["documents"] = [dict(space="S", name="D", title="", type="own_type", status="own_status", uri="")]
    snap.section("workflow").items["effective"] = [w for w in snap.section("workflow").items["effective"] if w["prototype"] != "Module"]
    assert health(snap)["H17"].status == S.PARTIAL_PASS
    enums = snap.section("enumerations").items["enumerations"]
    enums.append({"enum_id": "documents/document-status", "target_type": "own_type", "scope": "project", "options": [{"id": "other"}], "sources": []})
    assert health(snap)["H17"].status == S.FAIL
    enums[-1]["options"] = [{"id": "own_status"}]
    assert health(snap)["H17"].status == S.PASS
    s.close()


# ---------------------------------------------------------------- in a run
def test_a_run_compares_the_project_with_the_requirements(setup):  # noqa: F811
    ctx, env, _, _ = setup()
    text = REQS + "REQ-3: The role project_admn must exist.\nREQ-4: The system should be nice to use.\n"
    run = ctx.agents.create(text=text, env_id=env.id, project_id=PROJECT)
    run = ctx.agents.prepare(run.id)
    assert run.discovery.release == "2606" and run.discovery.project_id == PROJECT and run.step("configuration").status == StepStatus.DONE
    plan = ctx.agents.plan(run)
    assert set(run.methods) == {c.id for c in plan.cases}
    assert not run.areas and not run.verdict                                            # nothing is judged before the approval
    assert any(r.suggestions == ["project_admin"] for rs in run.config_refs.values() for r in rs)
    ctx.agents.approve(run.id, {c.id for c in plan.cases}, include_health=True)
    run = ctx.agents.execute(run.id)
    rec = ctx.agents.record(run)
    assert run.status == RunStatus.COMPLETED and run.step("compare").status == StepStatus.DONE
    assert sum(sum(a.requirement_results.values()) + sum(a.health_results.values()) for a in run.areas) == rec.total      # every result once
    roles = next(a for a in run.areas if a.area == "Roles")
    assert roles.requirement_results["fail"] == 1 and "project_admn" in roles.differences[0]
    assert run.untested == ["REQ-2", "REQ-4"]                                           # neither has a check without AI
    again = ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT)
    assert ctx.agents.prepare(again.id).discovery.changes_since


def test_blocked_checks_are_announced_before_the_approval(tmp_path, mock_server):
    ctx = build_context(db_path=tmp_path / "x.sqlite3", vault_backend=MemoryBackend(), http_transport=mock_server("2606")[1], log_to_file=False)
    try:
        env = ctx.environments.save(make_env(providers_enabled=[P.REST]), ADMIN_TOKEN)
        run = ctx.agents.create(text="REQ-1: Requirement work items can move from Draft to Reviewed.", env_id=env.id, project_id=PROJECT)
        run = ctx.agents.prepare(run.id)
        ids = {c.id for c in ctx.agents.plan(run).cases}
        blocked = [i for i in ids if run.methods[i].testability == T.BLOCKED]
        assert blocked and "Not possible here" in dict(ctx.agents.approval_text(run, ids, False))
        ctx.agents.approve(run.id, ids)
        run = ctx.agents.execute(run.id)
        assert {r.check_id for r in ctx.agents.record(run).results if r.status == S.BLOCKED} == set(blocked)
        assert run.untested == ["REQ-1"]
    finally:
        ctx.close()


def test_an_unreachable_server_stops_the_run_before_any_plan(tmp_path):
    def down(request):
        raise httpx.ConnectError("refused")
    ctx = build_context(db_path=tmp_path / "x.sqlite3", vault_backend=MemoryBackend(), http_transport=httpx.MockTransport(down), log_to_file=False)
    try:
        env = ctx.environments.save(make_env(), ADMIN_TOKEN)
        run = ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT)
        with pytest.raises(PavsError, match="cannot be reached"):
            ctx.agents.prepare(run.id)
        run = ctx.agents.get(run.id)
        assert run.status == RunStatus.FAILED and run.snapshot_id is None and ctx.inspection.history(env.id, PROJECT) == []
        assert ctx.agents.can_resume(run)
    finally:
        ctx.close()


def test_a_project_that_does_not_exist_is_never_judged_by_the_global_configuration(setup):  # noqa: F811
    """Found on a real server: a deleted project was read from the global files, and 'the type exists' passed for it."""
    ctx, env, _, _ = setup()
    run = ctx.agents.create(text=REQS, env_id=env.id, project_id="acme_dem")
    with pytest.raises(ConfigurationError, match="does not exist on this server.*Did you mean 'acme_demo'"):
        ctx.agents.prepare(run.id)
    with pytest.raises(ConfigurationError, match="does not exist on this server"):
        ctx.testing.run(env.id, "acme_dem", health=True)
    assert ctx.inspection.history(env.id, "acme_dem") == [] and ctx.agents.get(run.id).status == RunStatus.FAILED


def test_a_project_created_after_connecting_is_found(setup):  # noqa: F811
    ctx, env, _, _ = setup()
    ctx.connections.session(env.id).profile.projects = [p for p in ctx.connections.session(env.id).profile.projects if p.id != PROJECT]
    assert ctx.inspection.inspect(env.id, PROJECT)[1].section("roles").count()


def test_a_run_saved_by_the_previous_version_can_be_finished(setup):  # noqa: F811
    ctx, env, _, _ = setup()
    run = ctx.agents.prepare(ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT).id)
    old = run.model_dump(mode="json", exclude={"discovery", "config_refs", "methods", "areas", "untested"})
    old["steps"] = [x for x in old["steps"] if x["key"] in ("inspect", "rules", "analyst", "execute")]
    ctx.agents.repo.save(AgentRun.model_validate(old))
    ids = {c.id for c in ctx.agents.plan(run).cases}
    ctx.agents.approve(run.id, ids)
    run = ctx.agents.execute(run.id)
    assert run.status == RunStatus.COMPLETED and run.areas and run.discovery is None
    assert [x.key for x in run.steps] == ["inspect", "rules", "analyst", "browser", "execute", "compare", "evidence", "review", "defects"]


def test_a_failed_comparison_is_resumed_without_running_the_checks_again(setup, monkeypatch):  # noqa: F811
    ctx, env, _, _ = setup()
    run = ctx.agents.prepare(ctx.agents.create(text=REQS, env_id=env.id, project_id=PROJECT).id)
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    with monkeypatch.context() as m:
        m.setattr("pavs.services.agents.compare", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            ctx.agents.execute(run.id)
    first = ctx.agents.get(run.id)
    assert first.status == RunStatus.FAILED and first.test_run_id
    done = ctx.agents.resume(run.id)
    assert done.status == RunStatus.COMPLETED and done.test_run_id == first.test_run_id and done.areas


def test_untested_needs_a_verdict():
    r = Requirement(set_id="s", req_id="REQ-9", text="x")
    assert untested([r], []) == [r.label]


def test_page_shows_both_agents(setup):  # noqa: F811
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from pavs.ui.pages.agents import AgentsPage
    ctx, env, _, _ = setup()
    run = ctx.agents.prepare(ctx.agents.create(text=REQS + "REQ-3: The role <b>x</b> must exist.", env_id=env.id, project_id=PROJECT).id)
    page = AgentsPage(ctx)
    app.processEvents()
    assert "2606" in page.project.toPlainText() and "Endpoints known from" in page.project.toPlainText()
    assert "found: project_admin" in page.config.toPlainText()
    assert all(page.cases.item(i, 5).text() for i in range(page.cases.rowCount()))
    ctx.agents.approve(run.id, {c.id for c in ctx.agents.plan(run).cases})
    ctx.agents.execute(run.id)
    page._history_chosen()
    assert "Result by configuration area" in page.config.toPlainText()
    page.deleteLater()

"""Browser Automation agent. Real-browser tests run headless against the mock pages; a function stands in for the person."""
from urllib.parse import urlparse

import pytest

from pavs.app import build_context
from pavs.domain.agents import RunStatus, StepStatus
from pavs.domain.browser import UiField, UiInspection, UiLink, UiMenu, UiPage, UiPageState, UiShot, UiTarget, UiTargetKind, parse_targets
from pavs.domain.config import ConfigSnapshot
from pavs.domain.enums import TestStatus as S
from pavs.domain.errors import ConfigurationError, ServerExcluded
from pavs.domain.requirements import CheckKind as K
from pavs.domain.requirements import CheckSpec, Expectation as E, Requirement, Testability, TestCase
from pavs.engines.agents.analyst import DraftRequirement, validate
from pavs.engines.requirements.rules import Names, find_conflicts, generate_for_requirement
from pavs.engines.testing import ui_browser
from pavs.engines.testing.methods import method_for
from pavs.engines.testing.ui_browser import BrowserProblem, UiInspector, may_change
from pavs.engines.testing.ui_checks import evaluate, page_results
from pavs.engines.testing.view import ConfigView
from pavs.infra import paths
from pavs.infra.vault import MemoryBackend
from pavs.services.agents import RunCancelled
from tests.test_browser import needs_browser, served

BASE = "https://polarion.test/polarion"
RPC = BASE + "/gwt/com.polarion.UI/UniversalService"


# ---------------------------------------------------------------- which pages
def test_pages_can_be_ids_documents_or_pasted_addresses_of_this_project():
    got = parse_targets(f"REQ-1, Space A/My doc; Plain doc\n{BASE}/#/project/P1/workitem?id=REQ-2, {BASE}/#/project/P1/wiki/Space%20A/My%20doc", BASE, "P1")
    assert [(t.kind.value, t.ref) for t in got] == [("work_item", "REQ-1"), ("document", "Space A/My doc"), ("document", "_default/Plain doc"), ("work_item", "REQ-2")]
    assert got[1].url(BASE, "P1") == f"{BASE}/#/project/P1/wiki/Space%20A/My%20doc" and got[2].url(BASE, "P1").endswith("/wiki/Plain%20doc")
    assert got[0].url(BASE + "/", "P1") == f"{BASE}/#/project/P1/workitem?id=REQ-1"


@pytest.mark.parametrize("text,why", [
    ("https://other.test/polarion/#/project/P1/workitem?id=REQ-1", "chosen server"), ("https://polarion.test.evil/polarion/#/project/P1/workitem?id=R-1", "chosen server"),
    (f"{BASE}/#/project/P2/workitem?id=REQ-1", "project 'P2'"), (f"{BASE}/#/project/P1/administration", "not the address"), (f"{BASE}/#/user", "not the address"),
    ("a/b/c", "neither"), ("Space/", "neither"), (",".join(f"R-{i}" for i in range(11)), "At most 10")])
def test_other_addresses_are_refused(text, why):
    with pytest.raises(ConfigurationError, match=why):
        parse_targets(text, BASE, "P1")


# ---------------------------------------------------------------- the request guard
def rpc(cls="", service="com.polarion.alm.shared.UniversalService", call="initialize"):
    return f"7|2|9|http://x/|A|com.google.gwt.user.client.rpc.XsrfToken/4|T|{service}|{call}|{'com.polarion.alm.x.' + cls + '/12|' if cls else ''}1|2|"


@pytest.mark.parametrize("cls", ["LoadWorkItemRequest", "QuickCreateConfigRequest", "SmartTitle$ModelObjectTitleIconRequest", "TestRunBubbleParserRequest", "TestRunsRequest",
                                 "LoadSaveHookRequest", "DocumentLoadRequest", "WorkItemLinkRolesRequest", "ChangeWikiTitleDialog$GetCurrentWikiPageTitleRequest"])
def test_reading_requests_pass(cls):
    assert may_change("POST", RPC, rpc(cls)) is None


@pytest.mark.parametrize("cls", ["FormSaveRequest", "DleSaveRequest", "CreateFormSaveRequest", "DeleteWorkItemAction", "DuplicateWorkItemAction", "UpdateLinkCommand", "SaveRequest",
                                 "AutoSuspectSubSaveRequest", "RunImportPage$RunImportRequest", "FormDeleteRequest", "StringFieldEditor$SaveRequest", "DleCommentModel$CommentCreateRequest"])
def test_requests_that_change_something_are_named(cls):
    assert may_change("POST", RPC, rpc(cls)) == cls


def test_other_ways_to_change_something_are_named_too():
    wi = "com.polarion.alm.ui.client.WorkItemDataService"
    assert may_change("POST", RPC, rpc(service=wi, call="performAction")) == "WorkItemDataService.performAction"
    assert may_change("POST", RPC, rpc(service=wi, call="getActions")) is None
    assert may_change("POST", RPC, rpc(service="com.polarion.alm.ui.client.navigation.PortalDataService", call="saveUICustomizationData")) is None
    for method, url in (("POST", BASE + "/rest/v1/projects/p/workitems"), ("PATCH", BASE + "/rest/v1/x"), ("DELETE", RPC), ("POST", BASE + "/ws/services/TrackerWebService"), ("POST", RPC)):
        assert may_change(method, url, None)
    assert may_change("GET", BASE + "/rest/v1/x", None) is None and may_change("POST", BASE + "/gwt/com.polarion.UI/xsrf", "7|0|4|x|y|z|getNewXsrfToken|") is None


# ---------------------------------------------------------------- the fixed rules
NAMES = Names(types=["Requirement", "Test Case"], fields=["severity"])


def specs(text):
    return [c.check.describe() for c in generate_for_requirement(Requirement(text=text), NAMES).cases]


def test_sentences_about_the_user_interface():
    assert specs('The "+" menu above the title of a Requirement must offer "Parent Requirement".') == ["ui_menu_entry(menu=above, entry=Parent Requirement, type=Requirement) -> present"]
    assert specs("The '+' menu below the title must not contain 'Create Defect' and 'Delete Item'.") == [
        "ui_menu_entry(menu=below, entry=Create Defect) -> absent", "ui_menu_entry(menu=below, entry=Delete Item) -> absent"]
    assert specs('Links with the role "is derived from" must be shown above the title of AD-1.') == ["ui_link_shown(side=above, link_role=is derived from, item=AD-1) -> present"]
    assert specs("Links with the role is derived from must not be listed in the Linked Work Items table.") == ["ui_link_shown(side=table, link_role=is derived from) -> absent"]
    assert specs("The section Approvals must not be shown on the page of a Test Case.") == ["ui_field_shown(field=Approvals, type=Test Case) -> absent"]


def test_other_sentences_are_read_as_before():
    assert specs("A reviewer must not delete documents.") == ["permission(role=reviewer, permission=com.polarion.persistence.object.Module.delete) -> denied"]
    assert specs("The links must be shown above the title.") == [] and specs("The field Severity must be visible to everybody.") == []


def test_two_different_menu_entries_are_no_contradiction():
    a, b, c = (Requirement(text=f"The '+' menu above the title {t}.") for t in ("must offer 'A one'", "must not offer 'B two'", "must not offer 'A one'"))
    per = {r.id: generate_for_requirement(r, NAMES).cases for r in (a, b)}
    assert find_conflicts(per, {}) == []
    assert len(find_conflicts(per | {c.id: generate_for_requirement(c, NAMES).cases}, {})) == 1


def test_an_ai_proposal_about_the_user_interface_is_validated():
    r = Requirement(text="The plus menu above the title must offer Parent Requirement.")
    chk = lambda entry, menu="above": dict(title="t", polarity="positive", kind="ui_menu_entry", expect="present", quote="must offer Parent Requirement",  # noqa: E731
                                           targets=[{"name": "menu", "value": menu}, {"name": "entry", "value": entry}])
    d = DraftRequirement.model_validate(dict(ref="R1", understanding="", polarion_objects=[], expected_behaviour=[], missing_criteria=[], dependencies=[], manual=[],
                                             checks=[chk("Parent Requirement"), chk("Delete everything"), chk("Parent Requirement", "left")]))
    v = validate(d, r, [], None)
    assert [c.check.target for c in v.cases] == [{"menu": "above", "entry": "Parent Requirement"}] and v.cases[0].needs_approval
    assert "neither in the requirement" in v.rejected[0].reason and "must be one of above, below, any" in v.rejected[1].reason


# ---------------------------------------------------------------- verdicts from facts
def page(ref="AD-1", **kw):
    base = dict(target=UiTarget(kind=UiTargetKind.WORK_ITEM, ref=ref), state=UiPageState.OK, type="Requirement", has_link_table=True,
                menus=[UiMenu(side="above", shown=True, opened=True, closed=True, entries=["Parent Requirement"]), UiMenu(side="below", shown=True, opened=True, closed=True, entries=["Child Requirement"])],
                links=[UiLink(side=s, role="is derived from", item="AD-9") for s in ("above", "table")],
                fields=[UiField(id="severity", label="Severity", value="Must Have"), UiField(id="approvals", label="Approvals", panel=True)], shots=[UiShot(file="01.png", caption=f"{ref}: the page as opened")])
    return UiPage(**(base | kw))


VIEW = ConfigView(ConfigSnapshot(environment_id="e", project_id="p", release="2606", adapter="test"))


def verdict(kind, expect, *pages, **target):
    tc = TestCase(requirement_id="r", title="t", check=CheckSpec(kind=kind, expect=expect, target=target))
    return evaluate(tc, UiInspection(browser="b", user="u", pages=list(pages)), VIEW)


def test_menu_entries():
    m = lambda e, *p, **t: verdict(K.UI_MENU_ENTRY, e, *(p or (page(),)), **t).status  # noqa: E731
    assert m(E.PRESENT, menu="above", entry="parent requirement") == S.PASS and m(E.ABSENT, menu="above", entry="Parent Requirement") == S.FAIL
    assert m(E.PRESENT, menu="below", entry="Parent Requirement") == S.FAIL and m(E.ABSENT, menu="below", entry="Parent Requirement") == S.PASS
    assert m(E.PRESENT, menu="any", entry="Child Requirement") == S.PASS
    hidden = page(menus=[UiMenu(side="above"), UiMenu(side="below")])
    assert m(E.PRESENT, hidden, menu="above", entry="X") == S.FAIL and m(E.ABSENT, hidden, menu="above", entry="X") == S.PARTIAL_PASS     # perhaps only this user has no '+'
    broken = page(menus=[UiMenu(side="above", shown=True, problem="the menu did not open")])
    assert m(E.PRESENT, broken, menu="above", entry="X") == m(E.ABSENT, broken, menu="above", entry="X") == S.BLOCKED
    r = verdict(K.UI_MENU_ENTRY, E.PRESENT, page(), menu="above", entry="Parent Requirements")
    assert r.status == S.FAIL and "similar: Parent Requirement" in r.actual and any("screenshot 01.png" in e for e in r.evidence)


def test_places_of_links():
    lk = lambda e, *p, **t: verdict(K.UI_LINK_SHOWN, e, *(p or (page(),)), **t).status  # noqa: E731
    role = {"link_role": "is derived from"}
    assert lk(E.PRESENT, side="above", **role) == lk(E.PRESENT, side="table", **role) == lk(E.ABSENT, side="below", **role) == S.PASS
    assert lk(E.PRESENT, side="below", **role) == lk(E.ABSENT, side="above", **role) == S.FAIL
    assert lk(E.PRESENT, side="above", link_role="satisfies") == lk(E.ABSENT, side="above", link_role="satisfies") == S.BLOCKED       # no such link: nothing can be seen
    assert lk(E.PRESENT, side="above", linked_item="AD-77") == S.FAIL
    assert lk(E.PRESENT, page(has_link_table=False, links=[]), side="table", **role) == S.FAIL


def test_fields_and_sections():
    f = lambda e, **t: verdict(K.UI_FIELD_SHOWN, e, page(), **t).status  # noqa: E731
    assert f(E.PRESENT, field="Severity") == f(E.PRESENT, field="approvals") == f(E.ABSENT, field="Risk") == S.PASS
    assert f(E.PRESENT, field="Risk") == f(E.ABSENT, field="Severity") == f(E.PRESENT, field="Severity", value="Low") == S.FAIL
    assert f(E.PRESENT, field="Severity", value="must have") == S.PASS


def test_a_page_that_was_not_read_never_decides():
    lost = page("AD-2", state=UiPageState.NOT_FOUND, problem="does not exist")
    t = dict(menu="above", entry="Parent Requirement")
    assert verdict(K.UI_MENU_ENTRY, E.ABSENT, lost, **t).status == S.BLOCKED
    r = verdict(K.UI_MENU_ENTRY, E.PRESENT, page(), lost, **t)
    assert r.status == S.PASS and "AD-2: not used, does not exist" in r.evidence
    assert verdict(K.UI_MENU_ENTRY, E.PRESENT, page(type="Test Case"), type="Requirement", **t).status == S.BLOCKED
    assert verdict(K.UI_MENU_ENTRY, E.PRESENT, page(), item="AD-5", **t).status == S.BLOCKED
    assert verdict(K.UI_MENU_ENTRY, E.PRESENT, page(), page("AD-2", menus=[UiMenu(side="above", shown=True, opened=True, entries=["Z"])]), **t).status == S.FAIL     # one wrong page is enough


def test_prediction_and_result_agree_when_no_page_was_named():
    spec = CheckSpec(kind=K.UI_MENU_ENTRY, expect=E.PRESENT, target={"menu": "above", "entry": "X"})
    assert method_for(spec, VIEW, True).testability == Testability.BLOCKED and "Pages to look at" in method_for(spec, VIEW, True).detail
    assert method_for(spec, VIEW, False, ui=True).testability == Testability.EXECUTABLE
    assert evaluate(TestCase(requirement_id="r", title="t", check=spec), None, VIEW).status == S.BLOCKED
    wrong = CheckSpec(kind=K.UI_LINK_SHOWN, expect=E.PRESENT, target={"side": "left", "link_role": "x"})
    assert method_for(wrong, VIEW, True, ui=True).testability == Testability.BLOCKED


def test_results_about_the_pages():
    by = lambda *p, **k: {r.check_id: r.status for r in page_results(UiInspection(pages=list(p), **k))}  # noqa: E731
    assert by(page()) == {"U01:AD-1": S.PASS, "U02:AD-1": S.PASS, "U03:AD-1": S.PASS, "U04:AD-1": S.PASS}
    assert by(page(links=[UiLink(side="table", item="AD-9")], messages=["careful"])) | {} == {"U01:AD-1": S.PASS, "U02:AD-1": S.PARTIAL_PASS, "U03:AD-1": S.PASS, "U04:AD-1": S.PARTIAL_PASS}
    assert by(page(state=UiPageState.NOT_FOUND)) == {"U01:AD-1": S.FAIL} and by(page(state=UiPageState.UNKNOWN_LAYOUT)) == {"U01:AD-1": S.BLOCKED}
    assert by(page(), stopped_requests=["FormSaveRequest"])["U05"] == S.PARTIAL_PASS and by(page(edit_mode=True))["U05"] == S.FAIL


# ---------------------------------------------------------------- the real browser, headless
@pytest.fixture
def live():
    with served() as app:
        yield app


def person(page):
    page.fill("input[name=j_username]", "admin")
    page.fill("input[name=j_password]", "admin-test-pw")
    page.press("input[name=j_password]", "Enter")


def look(live, tmp_path, pages, who=person, **kw):
    insp = UiInspector(headless=True, person=who, **{k: kw.pop(k) for k in ("sign_in_timeout_s",) if k in kw})
    return insp.inspect(live.url, "acme_demo", parse_targets(pages, live.url, "acme_demo"), tmp_path / "shots", **kw)


@needs_browser
def test_a_work_item_page_is_read_and_nothing_is_chosen(live, tmp_path):
    ui = look(live, tmp_path, "AD-1")
    p = ui.pages[0]
    assert (p.state, p.type, ui.user, p.edit_mode) == (UiPageState.OK, "Requirement", "Mock Admin", False)
    assert p.messages == p.js_errors == []        # the notice about the licence is not about this page
    assert [(x.side, x.role, x.item) for x in p.links] == [("above", "is derived from", "AD-10"), ("below", "verified by", "AD-11"),
                                                           ("table", "is derived from", "AD-10"), ("table", "verified by", "AD-11")]
    assert [(m.side, m.opened, m.closed, m.entries[0]) for m in p.menus] == [("above", True, True, "Is Derived From Existing Business Process"), ("below", True, True, "Child Requirement")]
    assert {(f.id, f.label, f.value, f.panel) for f in p.fields} >= {("severity", "Severity", "Must Have", False), ("comments", "Comments", "", True)}
    assert len(p.shots) == 4 and all((tmp_path / "shots" / s.file).stat().st_size > 1000 and len(s.sha256) == 64 for s in p.shots)
    assert live.rpc and all("LoadWorkItemRequest" in b for b in live.rpc) and not ui.stopped_requests
    assert "admin-test-pw" not in ui.model_dump_json()


@needs_browser
def test_pages_that_are_different(live, tmp_path, monkeypatch):
    monkeypatch.setattr(ui_browser, "PAGE_TIMEOUT_S", 7)
    ui = look(live, tmp_path, "AD-2, AD-3, AD-7, AD-404, Space/My doc")
    plain, stuck, other, lost, doc = ui.pages
    assert plain.type == "Test Case" and not plain.has_link_table and [m.shown for m in plain.menus] == [False, False]
    assert stuck.menus[0].opened and not stuck.menus[0].closed and "loaded again" in stuck.menus[0].problem and stuck.menus[1].opened       # and it goes on
    assert other.state == UiPageState.UNKNOWN_LAYOUT and lost.state == UiPageState.NOT_FOUND and "does not exist" in lost.problem
    assert doc.state == UiPageState.OK and doc.items == ["AD-20 (Heading)", "AD-1 (Requirement)"] and doc.fields[0].value == "Draft" and doc.headings == ["H1 My doc"] and not doc.menus
    assert all("LoadWorkItemRequest" in b for b in live.rpc)


@needs_browser
def test_requests_that_would_change_something_never_reach_the_server(live, tmp_path):
    ui = look(live, tmp_path, "AD-8")
    assert ui.stopped_requests == ["FormSaveRequest"] and not any("SaveRequest" in b for b in live.rpc)
    assert {r.check_id: r.status for r in page_results(ui)}["U05"] == S.PARTIAL_PASS


@needs_browser
def test_without_a_sign_in_nothing_is_opened(live, tmp_path):
    with pytest.raises(BrowserProblem, match="Nobody signed in"):
        look(live, tmp_path, "AD-1", who=lambda page: None, sign_in_timeout_s=1.5)
    assert not live.rpc and not list((tmp_path / "shots").iterdir())                       # no picture of the login page either


@needs_browser
def test_a_closed_window_and_a_refused_server_are_explained(live, tmp_path):
    with pytest.raises(BrowserProblem, match="window was closed"):
        look(live, tmp_path, "AD-1", who=lambda page: page.close())
    before = len(live.requests)
    with pytest.raises(BrowserProblem):
        look(live, tmp_path, "AD-1", refused=lambda url: urlparse(url).hostname == "127.0.0.1")
    assert len(live.requests) == before


# ---------------------------------------------------------------- inside a run
REQS = ('REQ-1: The "+" menu above the title of AD-1 must offer "Parent Requirement".\n'
        'REQ-2: The "+" menu below the title of AD-1 must offer "Parent Requirement".\n'
        'REQ-3: The role project_admin must exist.\n')


@pytest.fixture
def ctx(live, tmp_path):
    c = build_context(db_path=tmp_path / "u.sqlite3", vault_backend=MemoryBackend(), log_to_file=False)
    out = c.connections.quick_connect(live.url, "admin", "admin-test-pw", token="test-token-admin")
    assert out.ok, out.message
    c.env_id = out.environment.id
    c.agents.browser.person = person
    yield c
    c.close()


def planned(c, pages="AD-1", text=REQS):
    run = c.agents.prepare(c.agents.create(text=text, env_id=c.env_id, project_id="acme_demo", pages=pages).id)
    return c.agents.approve(run.id, {x.id for x in c.agents.plan(run).cases})


@needs_browser
def test_a_run_with_pages(ctx, live):
    run = planned(ctx)
    text = dict(ctx.agents.approval_text(run, set(), False))
    assert "you sign in yourself" in text["Browser"] and "AD-1" in run.approvals[0].what and run.ui is None
    assert all(m.mechanism != "" for m in run.methods.values())
    live.requests.clear()
    run = ctx.agents.execute(run.id)
    rec = ctx.agents.record(run)
    got = {r.requirement_label: r.status for r in rec.results if r.requirement_label}
    assert got == {"REQ-1": S.PASS, "REQ-2": S.FAIL, "REQ-3": S.PASS} and run.status == RunStatus.COMPLETED
    assert next(a for a in run.areas if a.area == "User interface").requirement_results == {"pass": 1, "fail": 1}
    assert not [r for r in live.requests if r[0] in ("PUT", "PATCH", "DELETE")]
    folder = paths.evidence_dir(run.id)
    assert len(list(folder.glob("*.png"))) == 4 and "admin-test-pw" not in "\n".join(ctx.db._conn.iterdump())
    ctx.agents.delete(run.id)
    assert not folder.exists()


@needs_browser
def test_a_missed_sign_in_can_be_repeated_or_left_out(ctx):
    ctx.agents.browser.person, ctx.agents.browser.sign_in_timeout_s = (lambda page: None), 1
    run = planned(ctx)
    with pytest.raises(BrowserProblem):
        ctx.agents.execute(run.id)
    run = ctx.agents.get(run.id)
    assert run.status == RunStatus.FAILED and run.step("execute").status == StepStatus.BLOCKED and not run.test_run_id
    run = ctx.agents.resume(run.id, skip_browser=True)
    got = {r.requirement_label: r.status for r in ctx.agents.record(run).results}
    assert got == {"REQ-1": S.BLOCKED, "REQ-2": S.BLOCKED, "REQ-3": S.PASS} and run.step("browser").status == StepStatus.SKIPPED


@needs_browser
def test_stop_works_while_waiting_for_the_person(ctx):
    ctx.agents.browser.person = lambda page: None
    run = planned(ctx)
    with pytest.raises(RunCancelled):
        ctx.agents.execute(run.id, progress=lambda m, p: ctx.agents.cancel(run.id) if "please sign in" in m else None)
    assert ctx.agents.get(run.id).status == RunStatus.CANCELLED


def test_without_pages_no_browser_is_started(ctx, monkeypatch):
    monkeypatch.setattr(UiInspector, "inspect", lambda *a, **k: pytest.fail("no browser is needed"))
    run = ctx.agents.execute(planned(ctx, pages="", text="REQ-3: The role project_admin must exist.").id)
    assert run.verdict and run.step("browser").status == StepStatus.SKIPPED and not paths.evidence_dir(run.id).exists()


def test_pages_need_a_server_that_is_not_excluded(ctx, monkeypatch):
    with pytest.raises(ConfigurationError, match="environment and a project"):
        ctx.agents.create(text=REQS, pages="AD-1")
    run = planned(ctx)
    ctx.access.set_excluded(["127.0.0.1"])
    monkeypatch.setattr(UiInspector, "inspect", lambda *a, **k: pytest.fail("must not be opened"))
    with pytest.raises(ServerExcluded):
        ctx.agents.execute(run.id)


def test_a_run_approved_by_an_earlier_version_still_runs(ctx):
    run = planned(ctx, pages="", text="REQ-3: The role project_admin must exist.")
    run.steps = [s for s in run.steps if s.key not in ("browser", "workflow", "strategy", "review-plan", "review")]
    ctx.agents.repo.save(run)
    run = ctx.agents.execute(run.id)
    assert run.status == RunStatus.COMPLETED and [s.key for s in run.steps] == ["inspect", "rules", "analyst", "configuration", "browser", "execute", "compare", "evidence", "review", "defects"]


def test_browser_tab_shows_facts_and_screenshots(ctx, monkeypatch, tmp_path):
    import os
    import time
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtGui import QPixmap
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from pavs.ui.pages.agents import AgentsPage

    def seen(self, base_url, project_id, targets, folder, **kw):
        folder.mkdir(parents=True)
        pic = QPixmap(1600, 900)
        pic.fill()
        assert pic.save(str(folder / "01.png"))
        return UiInspection(browser="Test browser", user="Mock <Admin>", pages=[page(menus=[UiMenu(side="above", shown=True, opened=True, closed=True, entries=["Parent <Requirement>"])])])
    monkeypatch.setattr(UiInspector, "inspect", seen)
    w = AgentsPage(ctx)
    monkeypatch.setattr(w, "_confirm", lambda rows: True)

    def wait():
        t = time.time()
        while w._busy and time.time() - t < 30:
            app.processEvents()
            time.sleep(0.01)
        assert not w._busy
    w.project_box.setCurrentIndex(w.project_box.findData("acme_demo"))
    w.pages.setText("AD-1")
    w.text.setPlainText(REQS)
    w._start()
    wait()
    assert "Nothing was opened" in w.seen.toPlainText() and w.shot.text() == "No screenshots in this run."
    w._approve()
    wait()
    assert w.run.status == RunStatus.COMPLETED and w.shots.count() == 1 and not w.shot.pixmap().isNull()
    assert "Mock <Admin>" in w.seen.toPlainText() and "Parent <Requirement>" in w.seen.toPlainText()          # shown as text, not as HTML
    (paths.evidence_dir(w.run.id) / "01.png").unlink()
    w._show_shot()
    assert "no longer on this computer" in w.shot.text()
    w.deleteLater()

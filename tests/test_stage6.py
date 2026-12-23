"""Stage 6: the whole agent workflow on every release, hostile text on every page, secrets, and size (mock server)."""
import os
import re
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from mock_polarion import PROFILES, MockPolarion
from pavs.app import build_context
from pavs.domain.agents import ExecutionMode, RunStatus
from pavs.domain.enums import TestStatus as S
from pavs.domain.errors import ConfigurationError, PavsError, ServerExcluded
from pavs.domain.evidence import Match
from pavs.domain.testing import CheckResult, TestRunRecord
from pavs.engines.agents.evidence import read
from pavs.engines.analysis import server_logs
from pavs.infra.redaction import SecretRegistry, scrub, scrub_log
from pavs.infra.vault import MemoryBackend
from pavs.polarion.transport import BODY_EXCERPT, _excerpt

from .test_workflow_agent import PROJECT, nothing_left, plan, run_all

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

FUTURE = replace(PROFILES["2606"], key="2712", release="2712")          # not in any list of this application
EVERY = {**PROFILES, "2712": FUTURE}
TEXT = """REQ-1: Requirement work items can move from Draft to Reviewed.
REQ-2: Requirement work items cannot move from Draft to Approved.
REQ-3: The role internal_reviewer cannot delete Work Items.
REQ-4: The role auditor must exist.
REQ-5: The field severity is mandatory for Requirement work items.
REQ-6: Each Test Case must be linked to a Requirement.
"""
EXPECTED = {"REQ-1": S.PASS, "REQ-2": S.PASS, "REQ-3": S.PASS, "REQ-4": S.FAIL, "REQ-5": S.FAIL, "REQ-6": S.PASS}


@pytest.fixture
def server(tmp_path):
    """server(profile, ...) -> (context, [mock], [environment]); each profile answers at a host of its own."""
    made = []

    def make(*keys):
        apps = {f"p{k.replace('-', '')}.test": MockPolarion(EVERY[k]) for k in keys}
        wsgi = {h: httpx.WSGITransport(app=a) for h, a in apps.items()}

        class ByHost(httpx.BaseTransport):
            def handle_request(self, request):
                return wsgi[request.url.host].handle_request(request)
        ctx = build_context(db_path=tmp_path / "s6.sqlite3", vault_backend=MemoryBackend(), http_transport=ByHost(), log_to_file=False)
        made.append(ctx)
        envs = []
        for h in apps:
            env = ctx.connections.quick_connect(f"https://{h}/polarion", "admin", "admin-test-pw", token="test-token-admin").environment
            ctx.environments.allow_writes_in(env.id, PROJECT, "tester")
            ctx.environments.set_test_account(env.id, "internal_reviewer", "tester1", "test-token-tester")
            envs.append(ctx.environments.get(env.id))
        return ctx, list(apps.values()), envs
    yield make
    for c in made:
        c.close()


def verdicts(ctx, run):
    return {r.requirement_label: r.status for r in ctx.agents.record(run).results if r.requirement_label}


# ---------------------------------------------------------------- every release
@pytest.mark.parametrize("key", list(EVERY))
def test_read_only_workflow_on_every_release(server, tmp_path, key):
    ctx, (app,), (env,) = server(key)
    run = run_all(ctx, plan(ctx, env, TEXT, ExecutionMode.INSPECT))
    rec = ctx.agents.record(run)
    assert run.status == RunStatus.COMPLETED and run.release == EVERY[key].release
    assert verdicts(ctx, run) == EXPECTED
    assert all(r.actual and r.mechanism for r in rec.results)                       # no verdict without what was seen and how
    assert len(run.defects) == 2 and run.verdict == "FAILED" and not app.store.writes
    for kind in ("html", "pdf", "xlsx", "json", "csv"):
        out = tmp_path / f"r.{kind}"
        ctx.agents.export(run.id, out)
        assert out.stat().st_size > 200


@pytest.mark.parametrize("key", [k for k in EVERY if k != "2410-rest-off"])
def test_controlled_workflow_on_every_release(server, key):
    ctx, (app,), (env,) = server(key)
    run = run_all(ctx, plan(ctx, env, TEXT))
    assert verdicts(ctx, run) == EXPECTED and app.store.writes
    really = {r.requirement_label for r in ctx.agents.record(run).results if "behavioural" in r.mechanism}
    assert really == {"REQ-1", "REQ-2", "REQ-3"}
    assert nothing_left(ctx, app, env)


def test_without_rest_nothing_is_tried_and_nothing_passes(server):
    ctx, (app,), (env,) = server("2410-rest-off")
    run = plan(ctx, env, TEXT)
    assert run.scenarios and all(s.why_not for s in run.scenarios)
    with pytest.raises(ConfigurationError, match="None of the ticked checks can be tried"):
        run_all(ctx, run)
    assert ctx.agents.record(ctx.agents.get(run.id)) is None and not app.store.writes


def test_two_releases_side_by_side_keep_their_own_evidence(server):
    ctx, apps, envs = server("2410", "2606")
    runs = [run_all(ctx, plan(ctx, e, TEXT, ExecutionMode.INSPECT)) for e in envs]
    assert [r.release for r in runs] == ["2410", "2606"] and runs[0].snapshot_id != runs[1].snapshot_id
    recs = [ctx.agents.record(r) for r in runs]
    assert [r.environment_id for r in recs] == [e.id for e in envs] and recs[0].adapter != recs[1].adapter
    missing = [{(u.capability if hasattr(u, "capability") else str(u)) for u in r.discovery.unavailable} for r in runs]
    assert missing[0] and not missing[1]                                            # 2410 lacks what 2606 has, and says so


def test_excluded_server_gets_no_request(server):
    ctx, (app,), (env,) = server("2606")
    run = plan(ctx, env, TEXT, ExecutionMode.INSPECT)
    seen = []
    inner = app.__class__.__call__
    held = ctx.connections.session(env.id)
    ctx.access.set_excluded(["p2606.test"])
    app.__class__.__call__ = lambda self, *a: seen.append(a[0].get("PATH_INFO")) or inner(self, *a)
    try:
        for attempt in (lambda: plan(ctx, env, TEXT, ExecutionMode.INSPECT), lambda: run_all(ctx, run), lambda: ctx.connections.connect(env)):
            with pytest.raises(ServerExcluded):
                attempt()
        assert "excluded" in ctx.connections.quick_connect(env.base_url, "admin", "admin-test-pw").message
        assert ctx.agents.record(ctx.agents.get(run.id)) is None
        with pytest.raises(ServerExcluded):                                         # work that already runs when the entry is made
            held.transport.request("GET", env.base_url + "/", provider="rest")
        for older in (lambda: ctx.inspection.inspect(env.id, PROJECT), lambda: ctx.testing.run(env.id, PROJECT)):
            with pytest.raises(PavsError):                                          # the pages that were there before the agents
                older()
        assert ctx.connections.session(env.id) is None
    finally:
        app.__class__.__call__ = inner
    assert not seen


# ---------------------------------------------------------------- text from outside
EVIL = '<img src="file://evil.invalid/s/x.png">'


def test_text_from_outside_is_never_read_as_html(server, monkeypatch):
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QTextDocument

    from pavs.ui.main_window import MainWindow
    from pavs.ui.widgets import TextView
    loaded, boxes = [], []
    real = TextView.loadResource
    monkeypatch.setattr(TextView, "loadResource", lambda self, kind, url: loaded.append(url.toString()) or real(self, kind, url))
    for name in ("warning", "information", "critical", "question"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, staticmethod(lambda _p, _t, text, *a, **k: boxes.append(text)))
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    ctx, _, (env,) = server("2606")
    env = ctx.environments.save(env.model_copy(update={"name": f"Mock {EVIL}"}))
    run = run_all(ctx, plan(ctx, env, TEXT + f"REQ-7: The role {EVIL} must exist.\nREQ-8: {EVIL} should be fast and user friendly.\n", ExecutionMode.INSPECT))
    assert run.status == RunStatus.COMPLETED
    ctx.inspection.inspect(env.id, PROJECT)
    win = MainWindow(ctx)
    try:
        for row in range(win.nav.count()):
            win.nav.setCurrentRow(row)
            qapp.processEvents()
        win.environments.table.selectRow(0)
        page = win.agents
        for t in range(page.defects.rowCount()):
            page.defects.setCurrentCell(t, 0)
        qapp.processEvents()
        shown = "".join(v.toPlainText() for v in win.findChildren(QtWidgets.QTextEdit))
        assert "evil.invalid" in shown                                              # it is there, as text
        pictures = [v.objectName() for v in win.findChildren(QtWidgets.QTextEdit) if "\ufffc" in v.toPlainText()]
        assert not pictures and not loaded
        for label in win.findChildren(QtWidgets.QLabel):
            if "evil.invalid" in label.text() and label.textFormat() != Qt.PlainText:
                assert label.textFormat() == Qt.RichText and "<img" not in label.text()
            assert label.textFormat() != Qt.AutoText
        tips = [w.toolTip() for w in win.findChildren(QtWidgets.QWidget)]
        for table in win.findChildren(QtWidgets.QTableWidget):
            tips += [table.item(r, c).toolTip() for r in range(table.rowCount()) for c in range(table.columnCount()) if table.item(r, c)]
        assert not [t for t in tips if "<img" in t]
        page._say(EVIL, False)
        assert page.status.textFormat() == Qt.PlainText
    finally:
        win.close()
        win.deleteLater()
    assert not [b for b in boxes if "<img" in b]
    doc = QTextDocument()
    from pavs.ui.widgets import plain
    doc.setHtml(plain(f"a {EVIL}\nb"))
    assert doc.toPlainText() == f"a {EVIL}\nb"
    assert plain("a & b") == "a & b"


def test_message_boxes_and_views_use_the_protected_helpers():
    """New code must not bring back the unprotected ones."""
    import pavs.ui as ui
    from pathlib import Path
    bad = []
    for f in Path(ui.__file__).parent.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        if f.name != "widgets.py":
            bad += [f"{f.name}: QTextEdit()"] * len(re.findall(r"\bQTextEdit\(", text))
        for m in re.finditer(r"QMessageBox\.(?:warning|information|critical|question)\(([^\n]*)", text):
            if re.search(r"\{|str\(exc\)", m[1]) and "plain(" not in m[1]:
                bad.append(f"{f.name}: {m[0][:90]}")
    assert not bad


# ---------------------------------------------------------------- secrets
def test_a_secret_at_the_cut_is_removed_whole():
    SecretRegistry.register("S3cretValue-0123456789")
    body = "x" * (BODY_EXCERPT - 8) + "S3cretValue-0123456789 tail"
    cut = _excerpt(body.encode(), "text/plain")
    assert "S3cre" not in cut


def test_tokens_and_sessions_are_removed_and_ordinary_text_is_kept():
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyMSJ9.c2lnbmF0dXJl"
    assert jwt not in scrub(f"got {jwt} from the server") and "AB12CD" not in scrub("Cookie: JSESSIONID=AB12CD34")
    rule = "The password: must have 8 characters"
    assert scrub(rule) == rule                                                      # a requirement
    assert "hunter2" not in scrub_log("login with password: hunter2") and "abc" not in scrub_log("api_key = abc")


# ---------------------------------------------------------------- size
def big_log(folder, blocks, start):
    logger, rows = "com.polarion.scripting.workflow.ScriptFileLogger", []
    for i in range(blocks):
        at = start + timedelta(milliseconds=300 * i)
        head = f"{at:%Y-%m-%d %H:%M:%S},{at.microsecond // 1000:03} [exec-{i % 8} | cID:R{i} | u:u{i % 5} | i:acme/AD-{i}] INFO  {logger} - "
        rows += [head + "Starting execution of [acme/x.js]", head + "Script output:", head + "hello", head + "Evaluation of [acme/x.js] returned < null >",
                 head + "Execution of [acme/x.js] has ended after 12 ms. with status OK"]
    (folder / "log4j-scripts-20260101-0800-00.log").write_text("\n".join(rows), encoding="utf-8")


def test_a_large_log_is_searched_quickly_and_correctly(tmp_path):
    start = datetime(2026, 1, 31, 12, 0, 0)
    big_log(tmp_path, 12_000, start)                                                # one hour
    begin = (start + timedelta(minutes=30)).replace(tzinfo=timezone.utc)
    tests = [CheckResult(check_id=f"W-{i}", group="g", name="n", status=S.PASS, objects=[f"AD-{6000 + 4 * i}"],
                         started_at=begin + timedelta(seconds=1.2 * i), finished_at=begin + timedelta(seconds=1.2 * i + 1)) for i in range(40)]
    rec = TestRunRecord(environment_id="e", project_id=PROJECT, started_at=begin, finished_at=begin + timedelta(minutes=2), attempts=tests, accounts=[])
    t = time.process_time()
    out = read(server_logs.read_folder(tmp_path, begin), rec, False, str(tmp_path), True)
    used = time.process_time() - t
    named = [s for s in out.scripts if s.match == Match.NAMED]
    assert Counter(x for s in named for x in s.tests) == Counter(f"W-{i}" for i in range(40))
    assert "UTC+00:00" in out.clock and used < 30


def test_old_entries_are_passed_over_with_everything_that_belongs_to_them():
    line = "{} [t | cID:1 | u:x] ERROR a.B - {}"
    lines = [line.format("2026-01-29 10:00:00,000", "old"), "  at old.Trace", line.format("2026-01-31 10:00:00,000", "new"), "  at new.Trace",
             line.format("2026-13-45 99:00:00,000", "no date")]
    got = list(server_logs.parse(lines, since="2026-01-30 00:00:00"))
    assert [e.text.split("\n")[:2] for e in got] == [["new", "  at new.Trace"]]
    assert got[0].line == 3 and got[0].at == datetime(2026, 1, 31, 10)
    assert len(list(server_logs.parse(lines))) == 2


def test_a_plan_with_300_requirements_and_a_long_history(server):
    ctx, _, (env,) = server("2606")
    kinds = ["Requirement work items can move from Draft to Reviewed.", "The role auditor{} must exist.", "The field severity is mandatory for Requirement work items."]
    t = time.process_time()
    run = run_all(ctx, plan(ctx, env, "\n".join(f"REQ-{i}: {kinds[i % 3].format(i)}" for i in range(1, 301)), ExecutionMode.INSPECT))
    used = time.process_time() - t
    assert run.status == RunStatus.COMPLETED and len(verdicts(ctx, run)) == 300
    assert used < 60                                                                # was minutes when every defect asked about every check again
    for i in range(40):
        ctx.agents.repo.save(run.model_copy(update={"id": f"copy{i}"}))
    titles = ctx.agents.titles()
    assert [(x.id, x.task, x.project_id, x.environment_name) for x in titles] == [(x.id, x.task, x.project_id, x.environment_name) for x in ctx.agents.list()]
    assert not hasattr(titles[0], "defects")                                        # the list does not read whole runs


# ---------------------------------------------------------------- the installation
def test_self_check_names_what_works_and_what_is_missing(monkeypatch, capsys, tmp_path):
    import sys

    from pavs.cli import main
    from pavs.services import selfcheck
    monkeypatch.setattr(selfcheck, "_keyring", lambda: "not asked in tests")
    monkeypatch.setattr(selfcheck, "_playwright", lambda: "not started in tests")
    ctx = build_context(db_path=tmp_path / "c.sqlite3", vault_backend=MemoryBackend(), log_to_file=False)
    try:
        assert main(["self-check", "--strict"], ctx) == 0
        shown = capsys.readouterr().out
        assert "MISSING" not in shown and "PDF files: written and read back" in shown and "Claude SDK: version" in shown
        assert not ctx.agents.titles()                                              # the user's own data is not touched
        monkeypatch.setitem(sys.modules, "anthropic", None)
        assert main(["self-check"], ctx) == 0 and "not available  Claude SDK" in capsys.readouterr().out
        assert main(["self-check", "--strict"], ctx) == 1
        monkeypatch.setitem(sys.modules, "docx", None)
        assert main(["self-check"], ctx) == 1 and "MISSING  Word files" in capsys.readouterr().out
    finally:
        ctx.close()

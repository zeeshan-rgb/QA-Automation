"""AI workspace: requirement -> plan -> approval -> deterministic checks, with a visible difference between who said what."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea, QSpinBox, QSplitter, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from ...app import AppContext
from ...domain.agents import AgentRun, EventKind, ExecutionMode
from ...domain.enums import TestOrigin
from ...domain.errors import PavsError
from ...domain.evidence import ScriptState
from ...domain.review import Conclusion
from ...domain.tasks import MessageType
from ...infra import paths
from ...engines.agents.catalog import AGENTS, ANALYST, DEFECTS, ORCHESTRATOR, REVIEWER, STRATEGY
from ...services.agents import MODE_TEXT
from ...services.exchange import CONTEXT
from ...services.llm import RUN_PROVIDER
from ...services.orchestrator import MAX_PARALLEL
from ..control_center import ControlCenter
from ..dialogs.provider_dialog import ProviderDialog
from ...reporting.run_report import SECOND_TEXT, STATE_TEXT as SCRIPT_TEXT
from ..widgets import TextView, heading, item, make_table, plain
from ..workers import run_in_background
from .role_test import ORDER, STATUS_STYLE, STATUS_TEXT

CONCLUSION_STYLE = {Conclusion.PASS: "supported", Conclusion.FAIL: "unsupported", Conclusion.NEEDS_REVIEW: "needs_permission", Conclusion.INCONCLUSIVE: "partial", Conclusion.BLOCKED: "partial", Conclusion.NOT_TESTED: "unknown"}
RISK_STYLE = {"high": "unsupported", "medium": "partial", "low": "unknown"}
KIND_TEXT = {EventKind.AI: "AI", EventKind.TOOL: "Program", EventKind.RESULT: "Test result", EventKind.PERSON: "You", EventKind.SYSTEM: "Workspace"}
KIND_COLOR = {EventKind.AI: "#6d3fc0", EventKind.TOOL: "#5b6475", EventKind.RESULT: "#1e7a3c", EventKind.PERSON: "#2050b8", EventKind.SYSTEM: "#946200"}
STATE_TEXT = {"created": "Not started", "analysing": "Preparing the plan", "awaiting_approval": "Waiting for your approval", "approved": "Approved, not run yet",
              "executing": "Running the approved checks", "completed": "Finished", "failed": "Stopped with a problem", "cancelled": "Stopped by you",
              "interrupted": "Interrupted (the application was closed)", "paused": "Paused by you", "rejected": "You rejected the plan"}
LIVE_MS = 700                           # how often the page reads the database again while a run works


class _ShotArea(QScrollArea):
    """Tells when its size changed, so the screenshot always uses the width that is there."""
    resized = Signal()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt name)
        super().resizeEvent(event)
        self.resized.emit()


class AgentsPage(QWidget):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.setObjectName("page")
        self.ctx = ctx
        self.run: AgentRun | None = None
        self._busy = False
        self._messages_shown: tuple = ()
        self._path = ""

        # ---- the request
        self.env_box, self.project_box, self.provider_box, self.mode_box, self.source_box = (QComboBox() for _ in range(5))
        for b in (self.env_box, self.project_box, self.provider_box, self.mode_box, self.source_box):
            b.setMinimumContentsLength(14)
            b.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.env_box.currentIndexChanged.connect(self._env_changed)
        for m, text in MODE_TEXT.items():
            self.mode_box.addItem(text, m)
            if m == ExecutionMode.CONFIGURE:                # also refused in the service
                self.mode_box.model().item(self.mode_box.count() - 1).setEnabled(False)
        self.btn_providers = QPushButton("AI providers...")
        self.btn_providers.clicked.connect(self._providers)
        self.text = QPlainTextEdit()
        self.text.setPlaceholderText("Paste one or more requirements here, for example:\nREQ-1: Reviewers must not be able to delete documents.")
        self.text.setMinimumHeight(80)
        self.text.setMaximumHeight(130)
        self.source_box.currentIndexChanged.connect(self._source_changed)
        self.btn_file = QPushButton("Choose a file...")
        self.btn_file.clicked.connect(self._choose_file)
        self.btn_start = QPushButton("Analyse")
        self.btn_start.setObjectName("primary")
        self.btn_start.clicked.connect(self._start)
        grid = QGridLayout()
        for i, (label, w) in enumerate((("Environment", self.env_box), ("Project", self.project_box), ("AI provider", self.provider_box), ("Mode", self.mode_box))):
            grid.addWidget(QLabel(label), 0, i)
            grid.addWidget(w, 1, i)
            grid.setColumnStretch(i, 1)
        grid.addWidget(self.btn_providers, 1, 4)
        src = QHBoxLayout()
        src.addWidget(QLabel("Requirements from"))
        src.addWidget(self.source_box, 1)
        src.addWidget(self.btn_file)
        src.addWidget(self.btn_start)

        self.pages = QLineEdit()
        self.pages.setPlaceholderText("optional, for example: REQ-12; Space/Document name - opened in a browser window where you sign in yourself")
        look = QHBoxLayout()
        look.addWidget(QLabel("Pages to look at"))
        look.addWidget(self.pages, 1)
        self.scripts, self.script_folder, self.api = QCheckBox("Read the scripts"), QLineEdit(), QCheckBox("Test the REST API")
        self.scripts.setToolTip("Reads the scripts and templates of the project, and of the folder next to this. No script is run.")
        self.script_folder.setPlaceholderText("optional: folder with scripts")
        self.script_folder.setFixedWidth(210)
        self.api.setToolTip("Only reading: is a sign-in needed, are errors answered properly, what may the test accounts read. Failed and doubtful checks are read a second time.")
        self.scripts.toggled.connect(self.script_folder.setEnabled)
        for w in (self.scripts, self.script_folder, self.api):
            look.addWidget(w)

        # ---- the run
        self.history = QComboBox()
        self.history.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.history.setMinimumContentsLength(30)
        self.history.currentIndexChanged.connect(self._history_chosen)
        self.btn_resume, self.btn_no_ai, self.btn_no_browser, self.btn_pause, self.btn_stop, self.btn_cleanup, self.btn_delete = (QPushButton(t) for t in (
            "Resume", "Continue without AI", "Continue without browser", "Pause", "Stop", "Clean up test data...", "Delete run"))
        self.btn_cleanup.clicked.connect(self._cleanup)
        self.btn_delete.setObjectName("danger")
        self.btn_resume.clicked.connect(lambda: self._resume(False))
        self.btn_no_ai.clicked.connect(lambda: self._resume(True))
        self.btn_no_browser.clicked.connect(lambda: self._resume(False, True))
        self.btn_stop.clicked.connect(self._stop)
        self.btn_pause.setToolTip("Lets the working agents finish and starts no new one. Resume continues, also after a restart.")
        self.btn_pause.clicked.connect(self._pause)
        self.btn_delete.clicked.connect(self._delete)
        hrow = QHBoxLayout()
        self.btn_new = QPushButton("New run...")
        self.btn_new.clicked.connect(lambda: self._show_request(not self.request.isVisibleTo(self)))
        hrow.addWidget(QLabel("Run"))
        hrow.addWidget(self.history, 1)
        for b in (self.btn_new, self.btn_resume, self.btn_no_ai, self.btn_no_browser, self.btn_pause, self.btn_stop, self.btn_cleanup, self.btn_delete):
            hrow.addWidget(b)
        self.state = QLabel("")
        self.state.setWordWrap(True)
        self.state.setTextFormat(Qt.RichText)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.status = QLabel("")
        self.status.setWordWrap(True)

        self.cases = make_table(["Run", "Requirement", "Check", "Expected", "From", "How it is checked here", "Why", "Risk"])
        self.cases.horizontalHeader().moveSection(7, 2)            # shown beside the requirement; the column numbers stay
        self.cases.itemChanged.connect(self._ticked)
        self.health = QCheckBox("Also run the health checks")
        self.btn_ai_all = QPushButton("Tick all AI proposals")
        self.btn_ai_all.clicked.connect(self._tick_ai)
        self.btn_approve = QPushButton("Approve and run...")
        self.btn_approve.setObjectName("primary")
        self.btn_approve.clicked.connect(self._approve)
        self.btn_reject = QPushButton("Reject plan...")
        self.btn_reject.clicked.connect(self._reject)
        plan = QWidget()
        pl = QVBoxLayout(plan)
        pl.addWidget(self.cases, 1)
        prow = QHBoxLayout()
        self.plan_note = QLabel("")
        self.plan_note.setObjectName("muted")
        self.plan_note.setWordWrap(True)
        prow.addWidget(self.plan_note, 1)
        prow.addWidget(self.btn_ai_all)
        prow.addWidget(self.health)
        prow.addWidget(self.btn_reject)
        prow.addWidget(self.btn_approve)
        pl.addLayout(prow)

        self.scenarios = make_table(["Step", "Requirement", "What is tried", "Must happen", "Result", "What happened", "Needs"])
        self.scenario_note = QLabel("")
        self.scenario_note.setWordWrap(True)
        self.workflow_tab = QWidget()
        wl = QVBoxLayout(self.workflow_tab)
        wl.addWidget(self.scenario_note)
        wl.addWidget(self.scenarios, 1)

        self.analysis, self.project, self.config = _reader(), _reader(), _reader()
        self.results = make_table(["Result", "Requirement", "Check", "Expected", "Actual", "Evidence", "QA Reviewer"])
        self.results.horizontalHeader().moveSection(6, 1)           # beside the result, which is never changed; the column numbers stay
        self.btn_export = QPushButton("Export report...")
        self.btn_export.clicked.connect(self._export)
        self.results_tab = res = QWidget()
        rl = QVBoxLayout(res)
        self.verdict = QLabel("")
        self.verdict.setTextFormat(Qt.RichText)
        self.verdict.setWordWrap(True)
        rrow = QHBoxLayout()
        rrow.addWidget(self.verdict, 1)
        rrow.addWidget(self.btn_export)
        rl.addLayout(rrow)
        rl.addWidget(self.results, 1)
        self.conclusions = make_table(["Requirement", "Conclusion", "Why"])
        self.conclusions.currentCellChanged.connect(lambda *_a: self._show_conclusion())
        self.review_note, self.review_text = QLabel(""), _reader()
        self.review_note.setWordWrap(True)
        self.review_tab = QWidget()
        vl = QVBoxLayout(self.review_tab)
        vl.addWidget(self.review_note)
        halves = QSplitter(Qt.Horizontal)
        halves.addWidget(self.conclusions)
        halves.addWidget(self.review_text)
        halves.setSizes([420, 680])
        vl.addWidget(halves, 1)
        self.shots, self.shot, self.seen = QListWidget(), QLabel(""), _reader()
        self.shots.currentItemChanged.connect(lambda *_a: self._show_shot())
        self.shot.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        self.shot_area = _ShotArea()
        self.shot_area.resized.connect(self._show_shot)
        self.shot_area.setWidget(self.shot)
        self.shot_area.setWidgetResizable(True)
        self.browser_tab = QSplitter(Qt.Horizontal)
        left = QSplitter(Qt.Vertical)
        left.addWidget(self.shots)
        left.addWidget(self.seen)
        left.setStretchFactor(1, 2)
        self.browser_tab.addWidget(left)
        self.browser_tab.addWidget(self.shot_area)
        self.browser_tab.setSizes([420, 700])
        self.defects, self.defect_note, self.defect_text = make_table(["No.", "Severity", "Defect", "Cause is", "Requirements"]), QLabel(""), _reader()
        self.defect_note.setWordWrap(True)
        self.defects.currentCellChanged.connect(lambda *_a: self._show_defect())
        self.btn_explain = QPushButton("Explain with AI...")
        self.btn_explain.clicked.connect(self._explain)
        self.defects_tab = QWidget()
        dl = QVBoxLayout(self.defects_tab)
        drow = QHBoxLayout()
        drow.addWidget(self.defect_note, 1)
        drow.addWidget(self.btn_explain)
        dl.addLayout(drow)
        parts = QSplitter(Qt.Horizontal)
        parts.addWidget(self.defects)
        parts.addWidget(self.defect_text)
        parts.setSizes([500, 500])
        dl.addWidget(parts, 1)
        self.evidence, self.btn_logs = _reader(), QPushButton("Read logs from a folder...")
        self.btn_logs.clicked.connect(self._read_logs)
        self.evidence_tab = QWidget()
        el = QVBoxLayout(self.evidence_tab)
        erow = QHBoxLayout()
        note = QLabel("What was found behind the results. A log entry shows that a script ran and how it ended, not that it did its job.")
        note.setWordWrap(True)
        erow.addWidget(note, 1)
        erow.addWidget(self.btn_logs)
        el.addLayout(erow)
        el.addWidget(self.evidence, 1)
        self.activity = _reader()
        self.calls = make_table(["Time", "Agent", "Model", "Tokens in", "Tokens out", "Seconds", "Outcome", "Cost"])
        self.messages = make_table(["Time", "From", "To", "Type", "Message", "State"])
        self.messages.horizontalHeader().moveSection(5, 4)
        self.versions = make_table(["Shared by the agents", "Version", "Made by", "Time"])
        self.messages_tab = QSplitter(Qt.Vertical)
        for w in (self.messages, self.versions):
            self.messages_tab.addWidget(w)
        self.messages_tab.setSizes([400, 200])
        self.agents = make_table(["Agent", "State", "What it does", "Uses AI", "Is allowed to", "AI provider in new runs"])
        self.agents.horizontalHeader().moveSection(5, 2)
        self.models: dict[str, QComboBox] = {}
        for a in AGENTS:
            r = self.agents.rowCount()
            self.agents.insertRow(r)
            self.agents.setItem(r, 0, item(a.name))
            self.agents.setItem(r, 1, item({"ready": "Ready", "partly": "Partly built", "planned": f"Planned (stage {a.stage})"}[a.state],
                                           {"ready": "supported", "partly": "partial", "planned": "unknown"}[a.state]))
            self.agents.setItem(r, 2, item(a.purpose + (f" ({a.note})" if a.note else "")))
            self.agents.setItem(r, 3, item("yes, as advice" if a.uses_ai else "no"))
            may = "; ".join(sorted(p.value for p in a.may)) or "work with what is already in the run"
            self.agents.setItem(r, 4, item(may, tooltip=may))
            self.agents.setItem(r, 5, item(""))
            if a.uses_ai:
                box = self.models[a.name] = QComboBox()
                box.currentIndexChanged.connect(lambda _i, name=a.name: self._assign(name))
                self.agents.setCellWidget(r, 5, box)
        self.parallel = QSpinBox()
        self.parallel.setRange(1, MAX_PARALLEL)
        self.parallel.setValue(self.ctx.agents.parallel)
        self.parallel.setToolTip("1: one after another, as in earlier versions. More is faster, and puts more load on the Polarion server.")
        self.parallel.valueChanged.connect(self._parallel_changed)
        self.agents_tab = QWidget()
        gl = QVBoxLayout(self.agents_tab)
        grow = QHBoxLayout()
        grow.addWidget(QLabel("Agents that may work at the same time"))
        grow.addWidget(self.parallel)
        grow.addStretch(1)
        gl.addLayout(grow)
        gl.addWidget(self.agents, 1)
        self.chat = _reader()
        self.question = QLineEdit()
        self.question.setPlaceholderText("Ask about this run, for example: why did the second check fail?")
        self.question.returnPressed.connect(self._ask)
        self.btn_ask = QPushButton("Ask")
        self.btn_ask.clicked.connect(self._ask)
        ask = QWidget()
        al = QVBoxLayout(ask)
        al.addWidget(self.chat, 1)
        arow = QHBoxLayout()
        arow.addWidget(self.question, 1)
        arow.addWidget(self.btn_ask)
        al.addLayout(arow)

        self.center = ControlCenter()
        self.center.retry.connect(self._retry)
        self.center.show_plan.connect(lambda: self.tabs.setCurrentIndex(0))
        self.live = QTimer(self)
        self.live.setInterval(LIVE_MS)
        self.live.timeout.connect(self._live)

        self.tabs = QTabWidget()
        for name, w in (("Plan", plan), ("Control center", self.center), ("Requirement analysis", self.analysis), ("Project", self.project), ("Configuration", self.config), ("Workflow tests", self.workflow_tab), ("Results", res), ("Review", self.review_tab), ("Defects", self.defects_tab), ("Evidence", self.evidence_tab), ("Browser", self.browser_tab), ("Questions", ask), ("Activity", self.activity), ("Messages", self.messages_tab),
                        ("Model calls", self.calls), ("Agents", self.agents_tab)):
            self.tabs.addTab(w, name)
        self.tabs.setMinimumHeight(330)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.addWidget(heading("AI Workspace", "AI explains requirements and proposes checks. You approve them, and the test engine runs them. AI never decides whether a check passed."))
        self.request = QWidget()                                    # put away while a run works, so its agents have the room
        ql = QVBoxLayout(self.request)
        ql.setContentsMargins(0, 0, 0, 0)
        ql.addLayout(grid)
        ql.addLayout(src)
        ql.addWidget(self.text)
        ql.addLayout(look)
        lay.addWidget(self.request)
        lay.addLayout(hrow)
        lay.addWidget(self.state)
        lay.addWidget(self.progress)
        lay.addWidget(self.status)
        lay.addWidget(self.tabs, 1)
        self._show_request(True)
        self.refresh()

    def _show_request(self, on: bool) -> None:
        self.request.setVisible(on)
        self.btn_new.setText("Hide the request" if on else "New run...")

    # ------------------------------------------------------------------ choices
    def refresh(self) -> None:
        self._fill(self.env_box, [("(plan only, no server)", "")] + [(e.name, e.id) for e in self.ctx.environments.list()], first=1)
        self._env_changed()
        self._fill_providers()
        self._fill(self.source_box, [("the text below", "text"), ("a file", "file")] + [(s.name, s.id) for s in self.ctx.testing.sets()])
        self._source_changed()
        self._fill_history(self.run.id if self.run else None)

    @staticmethod
    def _fill(box: QComboBox, entries: list[tuple[str, object]], first: int = 0) -> None:
        current, had = box.currentData(), box.count() > 0
        box.blockSignals(True)
        box.clear()
        for text, data in entries:
            box.addItem(text, data)
        i = box.findData(current) if had else -1
        box.setCurrentIndex(i if i >= 0 else min(first, box.count() - 1))
        box.blockSignals(False)

    def _fill_providers(self) -> None:
        usable = [p for p in self.ctx.llm.list() if p.usable]
        default = self.ctx.llm.default()
        first = next((i for i, p in enumerate(usable, 1) if default and p.id == default.id), 0)
        self._fill(self.provider_box, [("none (fixed rules only)", "")] + [(f"{p.name} - {p.model}", p.id) for p in usable], first)

        ready = [("as chosen for the run", RUN_PROVIDER), ("without AI", "")] + [(f"{p.name} - {p.model}", p.id) for p in usable]
        for agent, choice in self.ctx.llm.assignments().items():
            box = self.models[agent]
            box.blockSignals(True)
            box.clear()
            for text, data in ready + ([] if choice in {d for _t, d in ready} else [("a provider that cannot be used now", choice)]):
                box.addItem(text, data)
            box.setCurrentIndex(box.findData(choice))
            box.blockSignals(False)

    def _assign(self, agent: str) -> None:
        try:
            self.ctx.llm.assign(agent, self.models[agent].currentData())
        except PavsError as exc:
            self._say(str(exc), False)
            self._fill_providers()

    def _env_changed(self) -> None:
        env_id = self.env_box.currentData()
        prof = self.ctx.connections.latest_profile(env_id) if env_id else None
        self._fill(self.project_box, [(p.id, p.id) for p in sorted(prof.projects if prof else [], key=lambda p: p.id.lower())])
        self.project_box.setEnabled(bool(env_id))
        for w in (self.pages, self.scripts, self.api):
            w.setEnabled(bool(env_id))
        self.script_folder.setEnabled(bool(env_id) and self.scripts.isChecked())

    def _source_changed(self) -> None:
        kind = self.source_box.currentData()
        self.text.setVisible(kind == "text")
        self.btn_file.setVisible(kind == "file")

    def _choose_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Requirements", "", "Requirements (*.txt *.md *.docx *.xlsx *.csv *.json *.yaml *.yml *.pdf);;All files (*)")
        if path:
            self._path = path
            self.btn_file.setText(path.replace("\\", "/").rsplit("/", 1)[-1])

    def _providers(self) -> None:
        ProviderDialog(self.ctx, self).exec()
        self._fill_providers()

    def _fill_history(self, select: str | None = None) -> None:
        runs = self.ctx.agents.titles()
        self.history.blockSignals(True)
        self.history.clear()
        for r in runs:
            where = f"{r.environment_name}/{r.project_id}" if r.environment_id else "plan only"
            self.history.addItem(f"{r.created_at.astimezone():%Y-%m-%d %H:%M}  {r.task[:60]}  [{where}]", r.id)
        i = self.history.findData(select) if select else 0 if runs else -1
        self.history.setCurrentIndex(i if i >= 0 else 0 if runs else -1)
        self.history.blockSignals(False)
        self._history_chosen()

    def _history_chosen(self) -> None:
        if self._busy:
            return
        run_id = self.history.currentData()
        self.run = self.ctx.agents.get(run_id) if run_id else None
        self._show()

    # ------------------------------------------------------------------ work
    def _start(self) -> None:
        if self._busy:
            return
        kind = self.source_box.currentData()
        env_id = self.env_box.currentData() or ""
        project = self.project_box.currentData() or "" if env_id else ""
        if env_id and not project:
            self._say("No projects are known for this environment yet. Connect on 'Connect & Test' first, or choose 'plan only'.", False)
            return
        if kind == "file" and not self._path:
            self._say("Choose a file first.", False)
            return
        src = {"text": self.text.toPlainText()} if kind == "text" else {"path": self._path} if kind == "file" else {"set_id": kind}
        try:
            self.run = self.ctx.agents.create(**src, env_id=env_id, project_id=project, provider_id=self.provider_box.currentData() or "",
                                              mode=ExecutionMode(self.mode_box.currentData()), pages=self.pages.text() if env_id else "",
                                              scripts=bool(env_id) and self.scripts.isChecked(), script_folder=self.script_folder.text(), api=bool(env_id) and self.api.isChecked())
        except (PavsError, OSError) as exc:
            self._say(str(exc), False)
            return
        self._fill_history(self.run.id)
        run_id = self.run.id
        self._go(lambda p: self.ctx.agents.prepare(run_id, p), tab=0)

    def _resume(self, skip_ai: bool, skip_browser: bool = False) -> None:
        if self.run is not None and not self._busy:
            run_id = self.run.id
            typed = self._typed_name() if self.run.approvals else ""
            if typed is not None:
                self._go(lambda p: self.ctx.agents.resume(run_id, p, skip_ai, skip_browser, typed), tab=self._outcome())

    def _outcome(self) -> int:
        """The tab to open when the work is finished: the plan before the approval, the results after it."""
        return self.tabs.indexOf(self.results_tab) if self.run.approvals else 0

    def _retry(self, key: str) -> None:
        if self.run is not None and not self._busy:
            run_id = self.run.id
            typed = self._typed_name() if self.run.approvals else ""
            if typed is not None:
                self._go(lambda p: self.ctx.agents.retry(run_id, key, p, typed), tab=self._outcome())

    def _reject(self) -> None:
        if self.run is None or self._busy:
            return
        reason, ok = QInputDialog.getText(self, "Reject the plan", "Nothing of this plan will be run. Why not? (optional, kept with the run)")
        if not ok:
            return
        try:
            self.run = self.ctx.agents.reject(self.run.id, reason)
        except PavsError as exc:
            self._say(str(exc), False)
        self._show()

    def _stop(self) -> None:
        if self.run is not None and self.ctx.agents.cancel(self.run.id):
            self._say("Stopping after the current request...", True)
            self.btn_stop.setEnabled(False)

    def _pause(self) -> None:
        if self.run is not None and self.ctx.agents.pause(self.run.id):
            self._say("Pausing: the working agents finish first...", True)
            self.btn_pause.setEnabled(False)

    def _parallel_changed(self, n: int) -> None:
        try:
            self.ctx.agents.set_parallel(n)                 # used from the next start or resume on
        except PavsError as exc:
            self._say(str(exc), False)

    def _chosen(self) -> set[str]:
        return {self.cases.item(i, 0).data(Qt.UserRole) for i in range(self.cases.rowCount()) if self.cases.item(i, 0).checkState() == Qt.Checked}

    def _approve(self) -> None:
        if self.run is None or self._busy:
            return
        chosen, health = self._chosen(), self.health.isChecked()
        try:
            rows = self.ctx.agents.approval_text(self.run, chosen, health)
        except PavsError as exc:
            self._say(str(exc), False)
            return
        if not self._confirm(rows):
            return
        typed = self._typed_name()
        if typed is None:
            return
        run_id = self.run.id
        try:
            self.run = self.ctx.agents.approve(run_id, chosen, health, typed, allow_project=True)       # the dialog says when this is still needed
        except PavsError as exc:
            self._say(str(exc), False)
            return
        self._go(lambda p: self.ctx.agents.execute(run_id, p, confirmation=typed), tab=self.tabs.indexOf(self.results_tab))

    def _confirm(self, rows: list[tuple[str, str]]) -> bool:
        box = QMessageBox(self)
        write = self.run.mode == ExecutionMode.CONTROLLED
        box.setIcon(QMessageBox.Warning if write else QMessageBox.Question)
        box.setWindowTitle("Approve test data" if write else "Approve the plan")
        box.setText(plain(f"Create temporary Work Items in project '{self.run.project_id}' and delete them again?") if write else "Run these checks?")
        box.setInformativeText(plain("\n".join(f"{k}: {v}" if k else f"    {v}" for k, v in rows)))
        go = box.addButton("Create test data and run" if write else "Approve and run", QMessageBox.AcceptRole)
        cancel = box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(cancel if write else go)
        box.exec()
        return box.clickedButton() is go

    def _typed_name(self) -> str | None:
        """'' when no name is needed, None when the person cancelled."""
        name = self.ctx.agents.needs_name(self.run)
        if not name:
            return ""
        typed, ok = QInputDialog.getText(self, "Production environment", plain(f"'{name}' is marked as PRODUCTION.\nType its exact name to allow test data: {name}"))
        return typed.strip() if ok else None

    def _cleanup(self) -> None:
        if self.run is None or self._busy:
            return
        left = self.ctx.agents.leftovers(self.run)
        if not left or QMessageBox.question(self, "Clean up test data", plain(f"Delete {len(left)} test Work Item(s) ({', '.join(a.label for a in left[:12])}) from project '{self.run.project_id}'?\n"
                                            "Only Work Items that this application created and that still carry its title are deleted. This cannot be undone.")) != QMessageBox.Yes:
            return
        typed = self._typed_name()
        if typed is None:
            return
        run_id = self.run.id
        self._go(lambda p: self.ctx.agents.cleanup(run_id, typed))

    def _ask(self) -> None:
        q = self.question.text().strip()
        if not q or self.run is None or self._busy:
            return
        run_id = self.run.id
        self._go(lambda p: self.ctx.agents.ask(run_id, q), done=lambda _a: self.question.clear())

    def _go(self, work, tab: int | None = None, done=None) -> None:
        self._busy = True
        self._say("Working...", True)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        if tab is not None:                                     # the work is shown while it goes on, its outcome afterwards
            self.tabs.setCurrentWidget(self.center)
            self._show_request(False)
        self._buttons()
        self._show_center()
        self.live.start()

        def on_progress(msg: str, pct: int) -> None:
            self.progress.setRange(0, 100)
            self.progress.setValue(pct)
            self.status.setText(msg)
            if self.run is not None:                        # live: what is shown is what was recorded, never an estimate of it
                self.run = self.ctx.agents.get(self.run.id)
                self._show_state()
                self._show_activity()

        def finished() -> None:
            self._busy = False
            self.live.stop()
            self.progress.setVisible(False)
            if self.run is not None:
                self.run = self.ctx.agents.get(self.run.id)
            self._show()
            if tab is not None and self.tabs.currentWidget() is self.center and self.ctx.agents.state(self.run) in ("awaiting_approval", "completed"):
                self.tabs.setCurrentIndex(tab)

        def ok(result) -> None:
            self._say("" if not isinstance(result, tuple) else f"{result[0]} test Work Item(s) deleted, still there: {', '.join(result[1]) or 'none'}.", True)
            if done:
                done(result)
        run_in_background(work, ok, lambda m: self._say(m.split(": ", 1)[-1], False), on_progress, finished)

    def _live(self) -> None:
        """While a run works: read again what was stored, also when no task reports anything."""
        if self.run is not None and self._busy:
            self.run = self.ctx.agents.get(self.run.id)
            self._show_state()
            self._show_center()

    def _show_center(self) -> None:
        try:
            watch = self.ctx.agents.watch(self.run.id) if self.run else None
        except PavsError:
            watch = None                                        # deleted meanwhile
        self.center.show_run(watch, lambda key: "The run is working." if self._busy else self.ctx.agents.why_no_retry(self.run, key))

    def _say(self, text: str, ok: bool) -> None:
        self.status.setStyleSheet("" if ok else "color: #b42318")
        self.status.setText(text)

    def _delete(self) -> None:
        if self.run is None or QMessageBox.question(self, "Delete run", "Delete this run with its activity, model-call log and screenshots? The test run stays in the test history.") != QMessageBox.Yes:
            return
        try:
            self.ctx.agents.delete(self.run.id)
        except PavsError as exc:
            self._say(str(exc), False)
            return
        self.run = None
        self._fill_history()

    def _export(self) -> None:
        if self.run is None or not self.run.test_run_id:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export report", f"agent-run-{self.run.project_id}.html", "HTML (*.html);;PDF (*.pdf);;Excel (*.xlsx);;JSON (*.json);;CSV, results only (*.csv)")
        if path:
            try:
                self._say(f"Saved to {self.ctx.agents.export(self.run.id, path)}", True)
            except Exception as exc:
                self._say(str(exc), False)
            self._show_activity()

    def _read_logs(self) -> None:
        if self.run is None or self._busy:
            return
        folder = QFileDialog.getExistingDirectory(self, "Folder with log4j-scripts-*.log and log4j-errors-*.log", self.ctx.agents.log_folder(self.run)[0])
        if folder:
            run_id = self.run.id
            self._go(lambda p: self.ctx.agents.read_logs(run_id, folder))

    def _explain(self) -> None:
        if self.run is None or self._busy or not self.run.defects:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("Explain with AI")
        box.setText(plain(f"Send the {len(self.run.defects)} defect(s) of this run to {self.ctx.agents.model_text(self.run, DEFECTS)}?"))
        box.setInformativeText("Sent: the defects, their evidence and the requirement texts. The answer is shown as advice and changes no result.")
        logs = QCheckBox("Also send what quotes the server log") if any(d.from_log for d in self.run.defects) else None
        if logs:
            box.setCheckBox(logs)
        go = box.addButton("Send", QMessageBox.AcceptRole)
        box.addButton("Cancel", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is go:
            run_id, with_logs = self.run.id, bool(logs and logs.isChecked())
            self._go(lambda p: self.ctx.agents.explain(run_id, with_logs))

    # ------------------------------------------------------------------ display
    def _buttons(self) -> None:
        run, idle = self.run, not self._busy
        state = self.ctx.agents.state(run) if run else ""
        resumable = bool(run) and idle and self.ctx.agents.can_resume(run) and not any(s.interrupted_write for s in run.steps)
        self.btn_start.setEnabled(idle)
        self.history.setEnabled(idle)
        self.btn_resume.setVisible(resumable)
        self.btn_no_ai.setVisible(resumable and any(bool(self.ctx.agents.provider_for(run, a)) and (s := run.step(k)) is not None and s.status.value not in ("done", "skipped") for k, a in (("analyst", ANALYST), ("strategy", STRATEGY), ("review-plan", REVIEWER))))
        look = run.step("browser") if run else None
        self.btn_no_browser.setVisible(resumable and bool(run.approvals) and bool(run.ui_targets) and (look is None or look.status.value not in ("done", "skipped")))
        for b in (self.btn_stop, self.btn_pause):
            b.setVisible(not idle)
            b.setEnabled(not idle)
        self.btn_delete.setEnabled(bool(run) and idle)
        self.btn_cleanup.setVisible(idle and bool(run) and bool(self.ctx.agents.leftovers(run)))
        waiting = idle and state == "awaiting_approval"
        self.btn_approve.setEnabled(waiting and bool(run.environment_id))
        self.btn_reject.setVisible(waiting)
        self.health.setEnabled(waiting)
        self.btn_ai_all.setEnabled(waiting)
        self.btn_ask.setEnabled(bool(run) and idle and bool(self.ctx.agents.provider_for(run, ORCHESTRATOR)))
        self.question.setEnabled(self.btn_ask.isEnabled())
        self.btn_export.setEnabled(bool(run) and idle and bool(run.test_run_id))
        self.btn_logs.setEnabled(idle and state == "completed")
        self.btn_explain.setEnabled(idle and bool(run) and bool(run.defects) and bool(self.ctx.agents.provider_for(run, DEFECTS)))
        self.btn_explain.setToolTip("" if self.btn_explain.isEnabled() else "Needs a run with defects that was started with an AI provider.")

    def _show(self) -> None:
        self._show_state()
        self._show_center()
        self._show_activity()
        run = self.run
        self.analysis.setHtml(self._analysis_html(run) if run else "")
        self.project.setHtml(self._project_html(run) + self._scripts_html(run) if run else "")
        self.config.setHtml(self._config_html(run) if run else "")
        self._show_browser(run)
        self._show_scenarios(run)
        self._show_defects(run)
        self.evidence.setHtml(self._evidence_html(run) if run else "")
        self.cases.blockSignals(True)
        self.cases.setRowCount(0)
        if run:
            try:
                plan = self.ctx.agents.plan(run)
            except PavsError:
                plan = None                                 # the requirement set was deleted
            waiting = self.ctx.agents.state(run) == "awaiting_approval"
            approved = set(run.approvals[-1].case_ids) if run.approvals else None
            labels = {r.id: r.label for r in plan.requirements} if plan else {}
            risks = {s.requirement_id: s for s in run.strategy.requirements} if run.strategy else {}
            for i, c in enumerate(plan.cases if plan else []):
                ai = c.origin == TestOrigin.AI_PROPOSED
                tick = QTableWidgetItem()
                tick.setFlags((Qt.ItemIsUserCheckable | Qt.ItemIsEnabled) if waiting else Qt.ItemIsEnabled)
                tick.setCheckState(Qt.Checked if (c.id in approved if approved is not None and not waiting else c.will_run) else Qt.Unchecked)
                tick.setData(Qt.UserRole, c.id)
                self.cases.insertRow(i)
                self.cases.setItem(i, 0, tick)
                self.cases.setItem(i, 1, item(labels.get(c.requirement_id, "")))
                self.cases.setItem(i, 2, item(c.title, tooltip=c.check.describe()))
                self.cases.setItem(i, 3, item(c.check.expect.value))
                self.cases.setItem(i, 4, item("AI proposal" if ai else "Your file" if c.origin == TestOrigin.MANUAL else "Fixed rule", "needs_permission" if ai else "unknown"))
                m = run.methods.get(c.id)
                can = m is None or m.testability.value == "executable"
                self.cases.setItem(i, 5, item((m.mechanism if can else f"not possible: {m.detail}") if m else "", None if can else "partial", tooltip=(m.detail or None) if m else None))
                self.cases.setItem(i, 6, item(c.rationale, tooltip=c.rationale))
                k = risks.get(c.requirement_id)
                self.cases.setItem(i, 7, item(k.risk if k else "", RISK_STYLE[k.risk] if k else None, tooltip="\n".join([*k.why, *k.gaps]) if k else None))
        self.cases.blockSignals(False)
        self._ticked()
        self._show_results()
        self._show_review()
        self.calls.setRowCount(0)
        for i, c in enumerate(self.ctx.agents.calls(run.id) if run else []):
            self.calls.insertRow(i)
            for j, v in enumerate([f"{c.at.astimezone():%H:%M:%S}", c.agent, f"{c.provider}: {c.model}", f"{c.input_tokens:,}", f"{c.output_tokens:,}", f"{c.duration_ms / 1000:.1f}"]):
                self.calls.setItem(i, j, item(v, tooltip=(c.request_excerpt or None) if j == 2 else None))
            self.calls.setItem(i, 6, item(c.outcome + (f": {c.detail}" if c.detail else ""), "supported" if c.outcome == "ok" else "unsupported"))
            self.calls.setItem(i, 7, item(f"{c.cost:,.4f} {c.currency}" if c.cost is not None else "no price entered"))
        self._buttons()

    def _show_state(self) -> None:
        run = self.run
        if run is None:
            self.state.setText("No run yet. Enter a requirement and press Analyse.")
            return
        marks = {"done": "&#10003;", "running": "&#9654;", "failed": "&#10007;", "skipped": "&ndash;", "pending": "&#9675;", "blocked": "&#8856;"}
        now = list(dict.fromkeys(s.agent for s in run.steps if s.status.value == "running"))
        u = self.ctx.agents.usage(run.id)
        parts = [f"<b>{STATE_TEXT[self.ctx.agents.state(run)]}</b>" + (f": {escape(run.error)}" if run.error else "")]
        left = [] if self._busy else self.ctx.agents.leftovers(run)
        if left:
            parts.insert(0, f"<b style='color:#b42318'>{len(left)} test Work Item(s) are still in project {escape(run.project_id)}: {escape(', '.join(a.label for a in left[:12]))}. Use 'Clean up test data'.</b>")
        if any(s.interrupted_write for s in run.steps) and not self._busy:
            parts.append("<span style='color:#b42318'>The controlled test did not finish and is not repeated automatically. Check the project, then start a new run.</span>")
        parts.append(f"Active agent{'s' if len(now) > 1 else ''}: {escape(', '.join(now)) if now else 'none'} &nbsp;|&nbsp; {escape(MODE_TEXT[run.mode])} &nbsp;|&nbsp; {escape(run.environment_name or 'plan only')}"
                     f"{' / ' + escape(run.project_id) if run.project_id else ''} &nbsp;|&nbsp; Polarion {escape(run.release or 'release not read yet')} &nbsp;|&nbsp; "
                     f"{escape(run.provider_name + ' ' + run.model if run.provider_id else 'fixed rules only')} &nbsp;|&nbsp; "
                     f"{u.calls} model call(s), {u.input_tokens:,} tokens in, {u.output_tokens:,} out" + (f", {escape(u.cost_text)}" if u.cost_text else ""))
        done = sum(s.status.value in ("done", "skipped") for s in run.steps)
        parts.append(f"{done} of {len(run.steps)} steps finished. The tab 'Control center' shows every step.")
        parts.append(" &nbsp; ".join(f"{marks[s.status.value]} {escape(s.title)}" + (f" <span style='color:#6b7487'>({escape(s.detail)})</span>" if s.detail else "")
                                  + (f" <span style='color:#b42318'>outdated: the {escape(' and the '.join(s.outdated))} changed</span>" if s.outdated else "") for s in run.steps if s.outdated or s.status.value not in ("done", "skipped", "pending")))
        self.state.setText("<br>".join(p for p in parts if p))

    def _show_activity(self) -> None:
        events = self.ctx.agents.events(self.run.id) if self.run else []
        line = lambda e: (f"<p style='margin:3px 0'><span style='color:#8a93a6'>{e.at.astimezone():%H:%M:%S}</span> "  # noqa: E731
                          f"<b style='color:{KIND_COLOR[e.kind]}'>{KIND_TEXT[e.kind]}</b>" + (f" <span style='color:#6b7487'>{escape(e.agent)}</span>" if e.agent else "")
                          + f": {escape(e.message).replace(chr(10), '<br>')}</p>")
        self.activity.setHtml("".join(line(e) for e in events))
        self.activity.verticalScrollBar().setValue(self.activity.verticalScrollBar().maximum())
        self._show_messages()
        talk = [e for e in events if e.data.get("chat")]
        self.chat.setHtml("".join(line(e) for e in talk) or "<p style='color:#6b7487'>Answers come from the model and are explanations only. They never change a plan or a result.</p>")
        self.chat.verticalScrollBar().setValue(self.chat.verticalScrollBar().maximum())

    def _show_messages(self) -> None:
        sent, made = (self.ctx.agents.messages(self.run.id), self.ctx.agents.context(self.run.id)) if self.run else ([], [])
        shape = (self.run.id if self.run else "", [(m.id, m.status) for m in sent], len(made))
        if shape == self._messages_shown:
            return
        self._messages_shown = shape
        self.messages.setRowCount(len(sent))
        for i, m in enumerate(sent):
            style = {MessageType.TASK_FAILED: "unsupported", MessageType.TASK_REFUSED: "unsupported", MessageType.CONFLICT_DETECTED: "partial", MessageType.APPROVAL_REQUIRED: "needs_permission"}.get(m.type)
            for j, v in enumerate([f"{m.at.astimezone():%H:%M:%S}", m.sender, m.receiver, m.type.value, m.content + (f" [{', '.join(m.evidence)}]" if m.evidence else ""), m.status]):
                self.messages.setItem(i, j, item(v, style if j == 3 else None, tooltip=v if len(v) > 60 else None))
        self.versions.setRowCount(len(made))
        for i, c in enumerate(made):
            for j, v in enumerate([CONTEXT[c.key][0] if c.key in CONTEXT else c.key, str(c.version), c.agent, f"{c.at.astimezone():%H:%M:%S}"]):
                self.versions.setItem(i, j, item(v))

    def _show_results(self) -> None:
        rec = self.ctx.agents.record(self.run) if self.run else None
        rows = sorted(rec.results, key=lambda r: (ORDER[r.status.value], r.group, r.check_id)) if rec else []
        self.results.setRowCount(len(rows))
        for i, r in enumerate(rows):
            self.results.setItem(i, 0, item(STATUS_TEXT[r.status.value], STATUS_STYLE[r.status.value]))
            for j, v in enumerate([r.requirement_label, r.name, r.expected, r.actual, " | ".join(r.evidence)], 1):
                self.results.setItem(i, j, item(v, tooltip=v if len(v) > 60 else None))
            x = self.run.review.of(r.check_id) if self.run.review else None
            self.results.setItem(i, 6, item(x.conclusion.value if x else "not reviewed", CONCLUSION_STYLE[x.conclusion] if x else "unknown", tooltip="\n".join(x.objections or x.confirmed) or None if x else None))
        self.verdict.setText(f"<b>{rec.verdict}</b>, decided by the test engine from {rec.total} check(s): "
                             + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in rec.counts().items() if n)
                             + (f"<br>The QA Reviewer does not confirm {n} of them. The tab 'Review' says why." if self.run.review and (n := len(self.run.review.held_back)) else "") if rec else
                             "The test run was deleted from the history." if self.run and self.run.test_run_id else "Nothing has been run yet.")

    def _show_review(self) -> None:
        """The conclusion per requirement. Where it differs from the results, the reason is next to it."""
        run, r = self.run, self.run.review if self.run else None
        self.review_note.setText("Nothing has been reviewed yet." if r is None and not (run and run.plan_review) else "The plan was reviewed. The conclusions follow after the approved checks were run." if r is None else
                                 f"The QA Reviewer looked at {len(r.results)} result(s) with rules of its own and held back {len(r.held_back)}. It never changes a result and never makes a PASS or FAIL. "
                                 "Select a requirement for the details.")
        self.conclusions.blockSignals(True)
        self.conclusions.setRowCount(len(r.requirements) if r else 0)
        for i, q in enumerate(r.requirements if r else []):
            for j, v in enumerate([q.requirement_label, q.conclusion.value, " ".join(q.why)]):
                self.conclusions.setItem(i, j, item(v, CONCLUSION_STYLE[q.conclusion] if j == 1 else None, tooltip=v if len(v) > 60 else None))
        self.conclusions.blockSignals(False)
        first = next((i for i, q in enumerate(r.requirements) if q.conclusion != Conclusion.PASS), 0) if r and r.requirements else -1
        self.conclusions.setCurrentCell(first, 0)
        self._show_conclusion()

    def _show_conclusion(self) -> None:
        run, r, out = self.run, self.run.review if self.run else None, ""
        i = self.conclusions.currentRow()
        if r and 0 <= i < len(r.requirements):
            q = r.requirements[i]
            out += f"<h3>{escape(q.requirement_label)}: {escape(q.conclusion.value)}</h3>" + _list("Why", q.why)
            out += _table(["Test engine", "QA Reviewer", "Check", "It rests on", "What the reviewer found"], [(STATUS_TEXT[x.result.value], x.conclusion.value, x.title, x.basis.value, "; ".join(x.objections or x.confirmed) or "-")
                                                                                                        for c in q.checks if (x := r.of(c)) is not None])
        if r and r.contradictions:
            out += "<h3>Contradicting findings</h3>" + _table(["Requirement", "Check", "First finding", "Second finding", "Where the difference can come from", "State"],
                                                                           [(c.requirement_label, c.title, f"{c.first_source}: {c.first}", f"{c.second_source}: {c.second}", c.reason, c.settled or "open: please decide") for c in r.contradictions])
        rest = [x for x in r.held_back if not x.requirement_ids] if r else []
        out += _list("Other results that are held back", [f"{x.title} ({STATUS_TEXT[x.result.value]}): {' '.join(x.objections)}" for x in rest])
        p = run.plan_review if run else None
        if p:
            line = lambda x: f"{x.requirement_label + ': ' if x.requirement_label else ''}{x.title + ': ' if x.title else ''}{x.text}"  # noqa: E731
            out += f"<h3>Review of the plan</h3><p>{p.checks} check(s) were looked at. {'' if p.remarks else 'No objection.'}</p>" + _list("Remarks", [line(x) for x in p.remarks])
            if p.questions:
                out += f"<p><b style='color:{KIND_COLOR[EventKind.AI]}'>AI, not verified:</b> questions to think about</p>" + _list("", [line(x) for x in p.questions])
        self.review_text.setHtml(out)

    def _show_scenarios(self, run: AgentRun | None) -> None:
        """What is planned, and next to it what the test engine recorded. A scenario without a result says so."""
        scenarios = run.scenarios if run else []
        write = bool(run) and run.mode == ExecutionMode.CONTROLLED
        rec = self.ctx.agents.record(run) if write else None
        results = {r.check_id: r for r in rec.attempts} if rec else {}
        chosen = set(run.approvals[-1].scenario_ids) if run and run.approvals else None
        self.scenario_note.setText("No transition, required field or permission in these requirements can be tried on test data." if not scenarios else
                                   "Tried on temporary Work Items after your approval, from top to bottom: first what must be refused, then what must work. The Work Items are deleted at the end."
                                   if write else "For information: these scenarios are not tried in read-only mode. To try them, start a run with the mode 'Controlled tests'.")
        self.scenarios.setRowCount(len(scenarios))
        for i, s in enumerate(scenarios):
            r = None if s.why_not else results.get(s.id) or next((results[c] for c in s.decides if c in results), None)     # permissions are recorded under their check
            needs = "; ".join([*(["fields " + ", ".join(dict.fromkeys(s.prefill + s.required_fields))] if s.prefill or s.required_fields else []), *(n.describe() for n in s.links)])
            seen = f"cannot be tried: {s.why_not}" if s.why_not else r.actual if r else "not in the approved plan" if write and chosen is not None and s.id not in chosen else ""
            more = [*(["Not prepared: " + "; ".join(s.conditions)] if s.conditions else []), *(["The server also runs: " + ", ".join(s.side_effects)] if s.side_effects else [])]
            for j, v in enumerate([f"{i + 1}  " + ("must be refused" if s.negative else "permission" if s.kind.value == "permission" else "must work"), ", ".join(s.requirements), s.title, s.expected]):
                self.scenarios.setItem(i, j, item(v))
            self.scenarios.setItem(i, 4, item(STATUS_TEXT[r.status.value] if r else "not tried", STATUS_STYLE[r.status.value] if r else "unknown"))
            self.scenarios.setItem(i, 5, item(seen, tooltip="\n".join(r.evidence) if r else None))
            self.scenarios.setItem(i, 6, item(" | ".join([x for x in (needs, *more) if x])))

    def _show_defects(self, run: AgentRun | None) -> None:
        found = (run.defects or []) if run else []
        self.defect_note.setText("Nothing has been analysed yet." if run is None or run.defects is None else "Nothing failed, so there is nothing to analyse." if not found else
                                 f"{len(found)} defect(s), found by comparing results, configuration and server log. Select one for the details. Nothing is repaired automatically.")
        self.defects.blockSignals(True)
        self.defects.setRowCount(len(found))
        for i, d in enumerate(found):
            style = {"high": "unsupported", "medium": "partial", "low": "unknown"}[d.severity]
            for j, v in enumerate([d.id, d.severity, d.title, {"proven": "proven", "likely": "likely", "open": "not known"}[d.basis.value], ", ".join(d.requirements)]):
                self.defects.setItem(i, j, item(v, style if j == 1 else None, tooltip=v if len(v) > 60 else None))
        self.defects.blockSignals(False)
        self.defects.setCurrentCell(0 if found else -1, 0)
        self._show_defect()

    def _show_defect(self) -> None:
        found, i = (self.run.defects or []) if self.run else [], self.defects.currentRow()
        summary = f"<p><b style='color:{KIND_COLOR[EventKind.AI]}'>AI summary, not a result:</b> {escape(self.run.ai_summary)}</p>" if self.run and self.run.ai_summary else ""
        if not 0 <= i < len(found):
            self.defect_text.setHtml(summary)
            return
        d = found[i]
        ai = "" if d.advice is None else f"<p><b style='color:{KIND_COLOR[EventKind.AI]}'>AI, not verified:</b> {escape(d.advice.explanation)}</p>" + _list("Possible causes (AI)", d.advice.causes) + _list("Steps (AI)", d.advice.steps)
        self.defect_text.setHtml(f"<h3>{escape(d.id)}: {escape(d.title)}</h3><p>{escape(d.kind.value)}, {escape(d.severity)} severity" + (f". It passed in the run of {escape(d.since)}" if d.since else "")
                                 + f"</p><p><b>Cause ({'not known for sure' if d.basis.value == 'open' else d.basis.value}):</b> {escape(d.cause)}</p><p><b>Suggestion:</b> {escape(d.suggestion)}</p>"
                                 + _list("Affected configuration", d.affected) + _list("Regression risk", d.risks) + _list("Evidence", d.evidence) + ai + summary)

    @staticmethod
    def _evidence_html(run: AgentRun) -> str:
        e = run.evidence
        if e is None:
            return "<p>No evidence has been collected yet.</p>"
        log = e.log
        out = _list("Missing evidence", e.gaps)
        if log.problem:
            return out + f"<p>No server log was read: {escape(log.problem)}</p>"
        out += _list("Server log", [f"Folder: {log.folder}", f"Files: {', '.join(log.files) or 'none from the time of this run'}", f"Time: {log.clock}",
                                    *([f"Left out, because they belong to somebody else: {log.unrelated} log entries of the same time"] if log.unrelated else [])])
        for s in log.scripts:
            color = {ScriptState.ENDED: "#1e7a3c", ScriptState.ERRORS: "#946200"}.get(s.state, "#b42318")
            out += (f"<p style='margin-bottom:0'><b>{escape(s.script)}</b> {s.at.astimezone():%H:%M:%S} <span style='color:{color}'>{escape(SCRIPT_TEXT[s.state])}</span>"
                    f" <span style='color:#6b7487'>{escape(s.match.value)}; {escape(s.file)}, line {s.line}</span></p>"
                    + (f"<p style='margin:0'>Returned: {escape(s.returned)}</p>" if s.returned else "") + f"<pre style='margin-top:2px'>{escape(chr(10).join(s.lines))}</pre>")
        for x in log.errors:
            out += f"<p style='margin-bottom:0'><b style='color:#b42318'>{escape(x.level)}</b> {x.at.astimezone():%H:%M:%S} {escape(x.source)} <span style='color:#6b7487'>{escape(x.match.value)}; {escape(x.file)}, line {x.line}</span></p><pre style='margin-top:2px'>{escape(x.text)}</pre>"
        return out + ("" if log.scripts or log.errors else "<p>The log holds no entry that belongs to this run.</p>")

    def _analysis_html(self, run: AgentRun) -> str:
        ul = _list
        out = [ul("Notes", run.notes)]
        try:
            plan = self.ctx.agents.plan(run)
        except PavsError:
            return "<p>The requirement set of this run was deleted.</p>"
        rated = {s.requirement_id: s for s in run.strategy.requirements} if run.strategy else {}
        insight = {i.requirement_id: i for i in run.insights}
        for r in plan.requirements:
            out.append(f"<h3>{escape(r.label)}</h3><p>{escape(r.text)}</p>" + ul("Acceptance criteria", r.acceptance_criteria))
            s = rated.get(r.id)
            if s:
                out.append(f"<p><b>Risk: {escape(s.risk)}</b> - {escape('; '.join(s.why))}. Planned: {escape(', '.join(f'{n} {k}' for k, n in s.kinds.items()) or 'nothing')}</p>" + ul("Not tested by this plan", s.gaps))
            i = insight.get(r.id)
            if i:
                out.append(f"<p><b style='color:{KIND_COLOR[EventKind.AI]}'>AI, not verified:</b> {escape(i.understanding)}</p>"
                           + ul("Polarion objects", i.polarion_objects) + ul("Expected behaviour", i.expected_behaviour)
                           + ul("Unclear or missing", i.missing_criteria) + ul("Depends on", i.dependencies))
            out.append(ul("Found by the fixed rules", [f.message for f in plan.findings if f.requirement_id == r.id]))
            for m in (m for m in run.manual if m.requirement_id == r.id):
                out.append(f"<p style='margin-bottom:0'><b>Test by hand (AI proposal): {escape(m.title)}</b>"
                           + ("" if m.grounded else " <span style='color:#946200'>- the quoted words are not in the requirement</span>")
                           + f"</p><ol style='margin-top:2px'>{''.join(f'<li>{escape(s)}</li>' for s in m.steps)}</ol><p>Expected: {escape(m.expected)}</p>")
            out.append(ul("AI proposals that were not used", [f"{x.title} [{x.proposal}]: {x.reason}" for x in run.rejected if x.requirement_label == r.label]))
        return "".join(out)

    @staticmethod
    def _project_html(run: AgentRun) -> str:
        d = run.discovery
        if d is None:
            return "<p>No project was read in this run.</p>" if not run.environment_id else \
                "<p>Not read yet, or this run was made by an earlier version of the application, which did not keep this overview.</p>"
        head = [("Release", f"{d.release or 'unknown'}" + (f" (internal {d.internal_version})" if d.internal_version else "") + (f", build {d.build}" if d.build else "")
                 + f", confidence {d.confidence:.0%}"), ("Recognised by", "; ".join(d.signals) or "nothing"), ("Version adapter", d.adapter),
                ("Endpoints known from", d.api), ("Project", d.project_id + (f" - {d.project_name}" if d.project_name else "")),
                *d.providers.items(), ("Capabilities", f"{d.capabilities_usable} of {d.capabilities_total} usable with this sign-in")]
        changes = d.changes or ["nothing changed in the areas that were read the same way both times"]
        return (_table([], head) + _list("Warnings", d.warnings)
                + _table(["Area", "Read", "Entries found", "Through"], [(a.title, a.status, a.found, ", ".join(a.providers) or "-") for a in d.areas])
                + _list("Could not be read", [f"{a.title}: {g}" for a in d.areas for g in a.gaps])
                + (_list(f"Changes since the inspection of {d.changes_since}", changes) if d.changes_since else "")
                + _list("Not available on this server or with this sign-in", d.unavailable))

    @staticmethod
    def _scripts_html(run: AgentRun) -> str:
        return "" if run.scripts is None else f"<h3>Scripts and templates: {escape(run.scripts.source)}</h3><p>Read, not run. These results join the test run.</p>" + _table(
            ["Rule", "State", "Found"], [(r.name, STATUS_TEXT[r.status.value], r.actual) for r in run.scripts.results]) + "".join(
            _list(r.name, r.evidence[1:]) for r in run.scripts.results if r.status.value in ("fail", "partial_pass", "blocked"))

    def _config_html(self, run: AgentRun) -> str:
        if not run.config_refs and not run.areas:
            return "<p>Nothing has been compared with a project configuration in this run.</p>"
        try:
            labels = {r.id: r.label for r in self.ctx.agents.plan(run).requirements}
        except PavsError:
            labels = {}                                     # the requirement set was deleted; the comparison was kept
        text = lambda c: ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in c.items()) or "-"  # noqa: E731
        out = ""
        if run.areas:
            out += "<h3>Result by configuration area</h3><p>Counted from the results of the test engine.</p>" + _table(
                ["Area", "Demanded by the requirements", "Health checks"], [(a.area, text(a.requirement_results), text(a.health_results)) for a in run.areas])
            out += _list("Differences", [f"{a.area}: {x}" for a in run.areas for x in a.differences]) + _list("Requirements without a verdict", run.untested)
        if run.second:
            out += "<h3>Checks, read a second time</h3><p>Through an API the first reading did not use. This changes no result.</p>" + _table(
                ["Requirement", "Check", "First", "Second", "Outcome"], [(s.requirement_label, s.title, s.first, s.second, SECOND_TEXT[s.agrees]) for s in run.second])
        if run.api:
            out += _list("Not asked through the REST API", run.api.notes)
        if run.config_refs:
            state = lambda x: "could not be looked up" if x.in_snapshot is None else f"found: {x.resolved_id}" if x.in_snapshot else \
                "not found" + (f"; similar: {', '.join(x.suggestions)}" if x.suggestions else "")  # noqa: E731
            out += "<h3>Names used by the checks</h3><p>For information, read before the approval. This is not a test result.</p>" + _table(
                ["Requirement", "Kind", "Name", "In the project"], [(labels.get(rid, ""), x.kind, x.name, state(x)) for rid, xs in run.config_refs.items() for x in xs])
        return out

    def _show_browser(self, run: AgentRun | None) -> None:
        self.shots.blockSignals(True)
        self.shots.clear()
        for p in run.ui.pages if run and run.ui else []:
            for s in p.shots:
                it = QListWidgetItem(s.caption)
                it.setData(Qt.UserRole, s.file)
                it.setToolTip(f"{s.taken_at.astimezone():%Y-%m-%d %H:%M:%S}")
                self.shots.addItem(it)
        self.shots.setCurrentRow(0 if self.shots.count() else -1)
        self.shots.blockSignals(False)
        self.seen.setHtml(self._seen_html(run) if run else "")
        self._show_shot()

    def _show_shot(self) -> None:
        it = self.shots.currentItem()
        if self.run is None or it is None:
            self.shot.setPixmap(QPixmap())
            self.shot.setText("No screenshots in this run.")
            return
        pic = QPixmap(str(paths.evidence_dir(self.run.id) / it.data(Qt.UserRole)))
        if pic.isNull():
            self.shot.setPixmap(QPixmap())
            self.shot.setText("This screenshot is no longer on this computer.")
            return
        width = max(self.shot_area.width() - 24, 300)          # the outer width: it does not change when a scroll bar appears
        self.shot.setPixmap(pic if pic.width() <= width else pic.scaledToWidth(width, Qt.SmoothTransformation))

    @staticmethod
    def _seen_html(run: AgentRun) -> str:
        if run.ui is None:
            return "<p>Nothing was opened in the browser yet.</p>" + _list("Pages of this run", [t.label for t in run.ui_targets]) if run.ui_targets else \
                "<p>No pages were named for this run. Enter a Work Item id or a document under 'Pages to look at' and start a new run.</p>"
        out = f"<p>{escape(run.ui.browser)}, signed in as {escape(run.ui.user or 'an unknown user')}. What was seen, not a test result:</p>"
        for p in run.ui.pages:
            out += f"<h3>{escape(p.target.label)}</h3><p>{escape(p.title or p.problem)}</p>"
            if p.state.value != "ok":
                continue
            out += _list("'+' menus", [f"{m.side} the title: {', '.join(m.entries) or m.problem}" for m in p.menus])
            out += _table(["Link", "Role", "Work Item"], [({"above": "above the title", "below": "below the title", "table": "table"}[x.side], x.role, x.title or x.item) for x in p.links]) if p.links else ""
            out += _table(["Field or section", "Shown value"], [(f.label, f.value[:120]) for f in p.fields]) if p.fields else ""
            out += _list("Headings", p.headings[:50]) + _list("Work Items in the document", p.items[:100])
            out += _list("Warnings and errors shown", p.messages) + _list("JavaScript errors", p.js_errors)
        return out + _list("Requests that were stopped before they were sent", run.ui.stopped_requests)

    def _ticked(self, *_a) -> None:
        if self.run is None:
            self.plan_note.setText("")
        elif not self.run.environment_id:
            self.plan_note.setText("This is a plan only. To run checks, start again with an environment.")
        else:
            self.plan_note.setText(f"{len(self._chosen())} of {self.cases.rowCount()} checks ticked. AI proposals start unticked: tick the ones you agree with.")

    def _tick_ai(self) -> None:
        for i in range(self.cases.rowCount()):
            if self.cases.item(i, 4).text() == "AI proposal":
                self.cases.item(i, 0).setCheckState(Qt.Checked)


def _list(title: str, xs: list[str]) -> str:
    return f"<p style='margin-bottom:0'><b>{escape(title)}</b></p><ul style='margin-top:2px'>{''.join(f'<li>{escape(x)}</li>' for x in xs)}</ul>" if xs else ""


def _table(head: list[str], rows) -> str:
    cells = lambda tag, xs: "".join(f"<{tag} align='left' style='padding:3px 14px 3px 0'>{escape(str(x))}</{tag}>" for x in xs)  # noqa: E731
    return "<table>" + (f"<tr>{cells('th', head)}</tr>" if head else "") + "".join(f"<tr>{cells('td', r)}</tr>" for r in rows) + "</table>"


def _reader() -> TextView:
    return TextView()

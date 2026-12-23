"""The control center of a run: every agent, the task graph, the timeline and the details of one agent.

It draws what `services.monitor.Watch` read from the database and keeps no state of its own about the run."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QScrollArea, QSplitter, QTabWidget, QToolTip, QVBoxLayout, QWidget

from ..services.monitor import APPROVAL, STATE, YOU, Axis, Bar, Node, Watch, seconds_text
from .theme import ACCENT, BORDER, CARD, MUTED, STATUS_COLORS, TEXT
from .widgets import TextView, item, make_table, plain

STYLE = {"running": "needs_permission", "you": "partial", "done": "supported", "failed": "unsupported", "interrupted": "partial", "blocked": "partial", "pending": "unknown", "skipped": "unknown", "unused": "unknown"}
BAR_STYLE = {"running": "needs_permission", "done": "supported", "failed": "unsupported", "timed_out": "unsupported", "stopped": "partial", "interrupted": "partial"}
MARK = {"running": "▶", "you": "?", "done": "✓", "failed": "✗", "interrupted": "!", "blocked": "⊘", "pending": "○", "skipped": "–"}


def _colors(style: str) -> tuple[QColor, QColor]:
    back, front = STATUS_COLORS[style]
    return QColor(back), QColor(front)


def _small(widget: QWidget, bold: bool = False, less: float = 1.5) -> QFont:
    f = QFont(widget.font())
    f.setPointSizeF(max(f.pointSizeF() - less, 7))
    f.setBold(bold)
    return f


def _two_lines(text: str, m: QFontMetrics, width: int) -> str:
    first, rest = "", text.split()
    while rest and m.horizontalAdvance(f"{first} {rest[0]}".strip()) <= width:
        first = f"{first} {rest.pop(0)}".strip()
    return f"{first}\n{m.elidedText(' '.join(rest), Qt.ElideRight, width)}" if first else m.elidedText(text, Qt.ElideRight, width)


class GraphView(QWidget):
    """The steps from left to right: above what happens before your approval, below what happens after it."""
    chosen = Signal(str)                # key of a step
    BOX, ROW, GAP, LANE = 72, 82, 24, 7

    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[Node] = []
        self.selected = ""
        self._places: dict[str, QRectF] = {}
        self._lanes: dict[tuple[str, str], float] = {}      # lines over more than one column pass below the boxes, each at its own height
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("Task graph")

    def show_nodes(self, nodes: list[Node]) -> None:
        if nodes != self.nodes:
            self.nodes = nodes
            self.setAccessibleDescription("; ".join(f"{n.title}: {STATE[n.state]}" for n in nodes))
            self._place()
            self.updateGeometry()
        self.update()

    def _halves(self) -> list[list[Node]]:
        return [x for x in ([n for n in self.nodes if not n.after_approval], [n for n in self.nodes if n.after_approval]) if x]

    def _columns(self) -> int:
        return max((n.level + 1 for n in self.nodes), default=1)

    def sizeHint(self) -> QSize:
        return QSize(self._columns() * 142, int(max((r.bottom() for r in self._places.values()), default=60) + 12))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place()

    def _place(self) -> None:
        self._places, self._lanes = {}, {}
        level = {n.key: n.level for n in self.nodes}
        wide = min(max((self.width() - 12) / self._columns(), 142), 210)
        top = 24.0
        for half in self._halves():
            rows: dict[int, int] = {}
            for n in half:
                r = rows.get(n.level, 0)
                rows[n.level] = r + 1
                self._places[n.key] = QRectF(8 + n.level * wide, top + r * self.ROW, wide - self.GAP, self.BOX)
            bottom = top + max(rows.values()) * self.ROW - (self.ROW - self.BOX) + 8
            long = [(k, n.key) for n in half for k in n.needs if k != APPROVAL and n.level - level[k] > 1]
            self._lanes |= {x: bottom + i * self.LANE for i, x in enumerate(long)}
            top = bottom + len(long) * self.LANE + 26
        self.setMinimumHeight(int(top - 20))

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor(CARD))
        by_key = {n.key: n for n in self.nodes}
        p.setFont(_small(self))
        for text, half in zip(("Before your approval: only reading", "After your approval"), self._halves()):
            p.setPen(QColor(MUTED))
            p.drawText(QPointF(8, self._places[half[0].key].top() - 8), text)
        for n in self.nodes:
            for k in n.needs:
                if k in self._places and by_key[k].after_approval == n.after_approval:
                    self._line(p, self._places[k], self._places[n.key], by_key[k].state == "done", self.selected in (k, n.key), self._lanes.get((k, n.key)))
        for n in self.nodes:
            self._box(p, n)
        p.end()

    @staticmethod
    def _line(p: QPainter, a: QRectF, b: QRectF, done: bool, strong: bool, lane: float | None) -> None:
        start, end = QPointF(a.right(), a.center().y()), QPointF(b.left(), b.center().y())
        path = QPainterPath(start)
        bend = 10 if lane is not None else max((end.x() - start.x()) / 2, 10)
        if lane is None:
            path.cubicTo(start + QPointF(bend, 0), end - QPointF(bend, 0), end)
        else:
            down, up = QPointF(start.x() + bend + 6, lane), QPointF(end.x() - bend - 6, lane)
            path.cubicTo(start + QPointF(bend, 0), QPointF(start.x() + 4, lane), down)
            path.lineTo(up)
            path.cubicTo(QPointF(end.x() - 4, lane), end - QPointF(bend, 0), end)
        color = QColor(ACCENT) if strong else QColor("#7fae8d") if done else QColor("#b9c1d0")
        p.setPen(QPen(color, 2 if strong else 1.4))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
        p.setBrush(color)
        p.setPen(Qt.NoPen)
        p.drawPolygon([end, end + QPointF(-6, -3.5), end + QPointF(-6, 3.5)])

    def _box(self, p: QPainter, n: Node) -> None:
        r = self._places[n.key]
        back, front = _colors(STYLE[n.state])
        p.setPen(QPen(QColor(ACCENT) if n.key == self.selected else front if n.state in ("running", "you", "failed") else QColor(BORDER), 2 if n.key == self.selected or n.state in ("running", "you") else 1,
                      Qt.DashLine if n.key == APPROVAL and n.key != self.selected else Qt.SolidLine))
        p.setBrush(back)
        p.drawRoundedRect(r, 6, 6)
        inner = r.adjusted(7, 4, -6, -4)
        bold, small = _small(self, True), _small(self)
        p.setPen(QColor(TEXT))
        p.setFont(bold)
        p.drawText(inner, Qt.AlignTop | Qt.AlignLeft, QFontMetrics(bold).elidedText(n.agent if n.key != APPROVAL else "You", Qt.ElideRight, int(inner.width())))
        line = QFontMetrics(small).height()
        p.setFont(small)
        p.drawText(QRectF(inner.left(), inner.top() + line + 1, inner.width(), 2 * line), Qt.AlignTop | Qt.AlignLeft | Qt.TextWordWrap, _two_lines(n.title, QFontMetrics(small), int(inner.width())))
        p.setPen(front)
        p.drawText(inner, Qt.AlignBottom | Qt.AlignLeft, QFontMetrics(small).elidedText(f"{MARK[n.state]} {STATE[n.state]}" + (f", {seconds_text(n.seconds)}" if n.seconds is not None else "")
                                                                                        + (f", attempt {n.attempts}" if n.attempts > 1 else ""), Qt.ElideRight, int(inner.width())))

    def _at(self, pos) -> Node | None:
        return next((n for n in self.nodes if self._places.get(n.key, QRectF()).contains(QPointF(pos))), None)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        n = self._at(event.position())
        if n is not None:
            self.chosen.emit(n.key)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        keys = [n.key for n in self.nodes]
        step = {Qt.Key_Right: 1, Qt.Key_Down: 1, Qt.Key_Left: -1, Qt.Key_Up: -1}.get(event.key())
        if step is None or not keys:
            super().keyPressEvent(event)
            return
        i = keys.index(self.selected) + step if self.selected in keys else 0
        self.chosen.emit(keys[min(max(i, 0), len(keys) - 1)])

    def event(self, event) -> bool:
        if event.type() == QEvent.ToolTip:
            n = self._at(event.pos())
            titles = {x.key: x.title for x in self.nodes}
            QToolTip.showText(event.globalPos(), plain("\n".join([n.title, f"{n.agent}: {STATE[n.state]}", *([n.detail] if n.detail else []), *([f"waits for: {', '.join(titles[k] for k in n.needs)}"] if n.needs else [])])) if n else "", self)
            return True
        return super().event(event)


class TimelineView(QWidget):
    """Every attempt as a bar from its real start to its real end. Bars above each other worked at the same time."""
    chosen = Signal(str)
    ROW, LEFT = 24, 172

    def __init__(self) -> None:
        super().__init__()
        self.bars: list[Bar] = []
        self.marks: list[tuple] = []        # (time, words) of decisions of a person
        self.selected = ""
        self.setMouseTracking(True)
        self.setAccessibleName("Timeline")

    def show_bars(self, bars: list[Bar], marks: list[tuple]) -> None:
        self.bars, self.marks = bars, marks
        self.setAccessibleDescription("; ".join(f"{b.agent}: {b.title}, {b.status}, {seconds_text((b.end - b.start).total_seconds())}" for b in bars))
        self.setMinimumHeight(len(self._names()) * self.ROW + 34)
        self.update()

    def _names(self) -> list[str]:
        return list(dict.fromkeys(b.agent for b in sorted(self.bars, key=lambda b: b.start)))

    def _rects(self) -> list[tuple[Bar, QRectF]]:
        if not self.bars:
            return []
        axis, names = Axis(self.bars), self._names()
        room = max(self.width() - self.LEFT - 14, 100)
        return [(b, QRectF(self.LEFT + axis.at(b.start) * room, 8 + names.index(b.agent) * self.ROW, max((axis.at(b.end) - axis.at(b.start)) * room, 3), self.ROW - 8)) for b in self.bars]

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor(CARD))
        font = _small(self, less=1)
        p.setFont(font)
        if not self.bars:
            p.setPen(QColor(MUTED))
            p.drawText(self.rect(), Qt.AlignCenter, "No task has been started yet.")
            return
        axis, names = Axis(self.bars), self._names()
        room, bottom = max(self.width() - self.LEFT - 14, 100), 4 + len(names) * self.ROW
        for x0, x1, s in axis.pauses:                       # nobody worked here
            gap = QRectF(self.LEFT + x0 * room, 4, (x1 - x0) * room, bottom - 4)
            p.fillRect(gap, QColor("#f0f1f4"))
        for i, name in enumerate(names):
            y = 4 + i * self.ROW
            p.setPen(QColor(BORDER))
            p.drawLine(0, y + self.ROW, self.width(), y + self.ROW)
            p.setPen(QColor(TEXT))
            p.drawText(QRectF(6, y, self.LEFT - 12, self.ROW), Qt.AlignVCenter | Qt.AlignLeft, QFontMetrics(font).elidedText(name, Qt.ElideRight, self.LEFT - 14))
        for b, r in self._rects():
            back, front = _colors(BAR_STYLE.get(b.status, "unknown"))
            p.setPen(QPen(QColor(ACCENT) if b.agent == self.selected else front, 2 if b.agent == self.selected else 1))
            p.setBrush(back)
            p.drawRoundedRect(r, 3, 3)
        for at, _words in self.marks:
            x = self.LEFT + axis.at(at) * room
            p.setPen(QPen(QColor("#946200"), 1.4, Qt.DashLine))
            p.drawLine(QPointF(x, 4), QPointF(x, bottom))
        p.setPen(QColor(MUTED))
        first, last = min(b.start for b in self.bars), max(b.end for b in self.bars)
        under = QRectF(self.LEFT, bottom + 4, room, 20)
        p.drawText(under, Qt.AlignLeft | Qt.AlignVCenter, f"{first.astimezone():%H:%M:%S}")
        p.drawText(under, Qt.AlignRight | Qt.AlignVCenter, f"{last.astimezone():%H:%M:%S}")
        if axis.pauses:
            p.drawText(under, Qt.AlignHCenter | Qt.AlignVCenter, "grey: nobody worked, drawn shorter" + ("; dashed line: your decision" if self.marks else ""))
        p.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        hit = next((b for b, r in self._rects() if r.adjusted(-2, -2, 2, 2).contains(event.position())), None)
        if hit is None and self.bars:
            row = int((event.position().y() - 4) // self.ROW)
            hit = next((b for b in self.bars if 0 <= row < len(self._names()) and b.agent == self._names()[row]), None)
        if hit is not None:
            self.chosen.emit(hit.agent)

    def event(self, event) -> bool:
        if event.type() == QEvent.ToolTip:
            b = next((b for b, r in self._rects() if r.adjusted(-2, -2, 2, 2).contains(QPointF(event.pos()))), None)
            QToolTip.showText(event.globalPos(), plain(f"{b.title}\n{b.start.astimezone():%H:%M:%S}, {seconds_text((b.end - b.start).total_seconds())}, {b.status.replace('_', ' ')}" + (f"\n{b.detail}" if b.detail else "")) if b else "", self)
            return True
        return super().event(event)


class ControlCenter(QWidget):
    retry = Signal(str)                 # key of the failed step
    show_plan = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.watch: Watch | None = None
        self.agent, self.step = "", ""
        self._follow = True                 # until somebody selects an agent, the one that needs attention is shown
        self._shown: dict[str, object] = {}
        self.note = QLabel("")
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.PlainText)
        self.btn_plan = QPushButton("Look at the plan")
        self.btn_plan.clicked.connect(self.show_plan)
        self.agents = make_table(["Agent", "State", "Current task", "Steps", "Worked", "AI model", "Last activity"], stretch_last=False)
        for i, w in ((0, 170), (2, 250), (6, 330)):
            self.agents.horizontalHeader().setSectionResizeMode(i, self.agents.horizontalHeader().ResizeMode.Interactive)
            self.agents.setColumnWidth(i, w)
        self.agents.currentCellChanged.connect(lambda row, *_a: self._row(row))
        self.graph, self.timeline = GraphView(), TimelineView()
        self.graph.chosen.connect(self._node)
        self.timeline.chosen.connect(self.choose)
        self.moments = make_table(["Time", "Phase", "Who", "What", "At work beside it"])
        self.beside = QLabel("")
        self.beside.setWordWrap(True)
        time = QWidget()
        tl = QVBoxLayout(time)
        tl.setContentsMargins(0, 6, 0, 0)
        tl.addWidget(self.beside)
        parts = QSplitter(Qt.Vertical)
        parts.addWidget(_scroll(self.timeline))
        parts.addWidget(self.moments)
        parts.setSizes([230, 200])
        tl.addWidget(parts, 1)
        self.views = QTabWidget()
        for name, w in (("Agents", self.agents), ("Task graph", _scroll(self.graph)), ("Timeline", time)):
            self.views.addTab(w, name)
        self.about = TextView()
        self.btn_retry = QPushButton("Try this step again")
        self.btn_retry.clicked.connect(lambda: self.step and self.retry.emit(self.step))
        self.why = QLabel("")
        self.why.setWordWrap(True)
        self.why.setObjectName("muted")
        side = QWidget()
        sl = QVBoxLayout(side)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.addWidget(self.about, 1)
        sl.addWidget(self.why)
        sl.addWidget(self.btn_retry)
        halves = QSplitter(Qt.Horizontal)
        halves.addWidget(self.views)
        halves.addWidget(side)
        halves.setSizes([760, 380])
        halves.setStretchFactor(0, 2)
        halves.setStretchFactor(1, 1)
        top = QHBoxLayout()
        top.addWidget(self.note, 1)
        top.addWidget(self.btn_plan)
        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(halves, 1)
        self.show_run(None)

    # ------------------------------------------------------------------ what is shown
    def show_run(self, watch: Watch | None, no_retry=lambda key: "") -> None:
        """`no_retry(key)`: why a step cannot be tried again, or ''."""
        other = watch is None or self.watch is None or watch.run.id != self.watch.run.id
        self.watch, self._no_retry = watch, no_retry
        if other:
            self.agent, self.step, self._shown, self._follow = "", "", {}, True
            self.graph.selected = self.timeline.selected = ""
        self.btn_plan.setVisible(watch is not None and watch.state == "awaiting_approval")
        if watch is None:
            self.note.setText("No run yet. When one works, every agent and its task is shown here.")
            self.agents.setRowCount(0)
            self.moments.setRowCount(0)
            self.beside.setText("")
            self.graph.show_nodes([])
            self.timeline.show_bars([], [])
            self._details()
            return
        lines = watch.agents()
        if self._follow:
            self.step = ""
            self.agent = next((x.agent for s in ("failed", "running", "interrupted") for x in lines if x.state == s and x.role and x.agent != lines[0].agent), lines[0].agent)
        self._note(watch)
        self._agents(lines)
        self.graph.show_nodes(watch.graph())
        bars = watch.bars()
        self.timeline.show_bars(bars, [(a.at, "approved") for a in watch.run.approvals] + ([(watch.run.rejection.at, "rejected")] if watch.run.rejection else []))
        most, both, busy = watch.together()
        self.beside.setText(f"At most {most} task(s) at the same moment. {seconds_text(both)} of {seconds_text(busy)} working time with two or more." if bars else "")
        self._history(watch)
        self._details()

    def _note(self, w: Watch) -> None:
        asked = [m.content for m in w.messages if m.type.value == "APPROVAL_REQUIRED" and m.task]
        counts = {k: sum(w.step_state(s) == k for s in w.run.steps) for k in ("running", "done", "skipped", "pending", "failed", "interrupted", "blocked")}
        words = ", ".join(f"{n} {STATE[k]}" for k, n in counts.items() if n)
        first = {"awaiting_approval": "Waiting for you: approve or reject the plan.", "rejected": "You rejected this plan. Nothing was run.", "paused": "Paused by you. 'Resume' continues.",
                 "failed": "A step failed. Select it to see why and to try it again."}.get(w.state, "")
        self.note.setText(" ".join([x for x in (first, f"{len(w.run.steps)} steps: {words}.", *(f"An agent asked for something that needs your approval: {x}" for x in asked)) if x]))

    def _agents(self, lines) -> None:
        self.agents.blockSignals(True)
        self.agents.setRowCount(len(lines))
        for i, x in enumerate(lines):
            last = f"{x.last_at.astimezone():%H:%M:%S} {x.last}" if x.last_at else ""
            for j, (v, style, tip) in enumerate([(x.agent, None, x.role), (STATE[x.state], STYLE[x.state], None), (x.task, None, x.task), (f"{x.finished} of {x.total}" if x.total else "", None, None),
                                                 (seconds_text(x.seconds), None, None), (x.model or "no AI", None, None), (last, None, last)]):
                _set(self.agents, i, j, v, style, tip)
            if x.agent == self.agent:
                self.agents.setCurrentCell(i, 0)
        self.agents.blockSignals(False)

    def _history(self, w: Watch) -> None:
        rows = w.history()
        if self._shown.get("history") == (len(rows), rows[-1:]):
            return
        self._shown["history"] = (len(rows), rows[-1:])
        self.moments.setRowCount(len(rows))
        for i, m in enumerate(rows):
            for j, v in enumerate([f"{m.at.astimezone():%H:%M:%S}", m.phase, m.who, m.what, m.beside]):
                _set(self.moments, i, j, v, "unsupported" if m.bad and j == 1 else None, v if len(v) > 60 else None)
        if w.alive:
            self.moments.scrollToBottom()

    def _details(self) -> None:
        w, steps = self.watch, []
        html = ""
        if w is not None and self.step == APPROVAL:
            n = next(n for n in w.graph() if n.key == APPROVAL)
            html = f"<h3>Your approval: {escape(STATE[n.state])}</h3>" + _part("Approved", [f"{a.at.astimezone():%Y-%m-%d %H:%M:%S} by {a.by}: {a.what}" for a in w.run.approvals]) \
                + (_part("Rejected", [f"{w.run.rejection.at.astimezone():%Y-%m-%d %H:%M:%S} by {w.run.rejection.by}. {w.run.rejection.reason}"]) if w.run.rejection else "")
        elif w is not None and self.agent:
            steps = [s for s in w.run.steps if s.agent == self.agent]
            line = next((x for x in w.agents() if x.agent == self.agent), None)
            html = f"<h3>{escape(self.agent)}" + (f": {escape(STATE[line.state])}" if line else "") + "</h3>" + "".join(_part(t, xs) for t, xs in w.about(self.agent))
        if self._shown.get("about") != html:                    # otherwise the reader would lose the place while the run works
            same = self._shown.get("about_of") == (self.agent, self.step)
            at = self.about.verticalScrollBar().value() if same else 0
            self.about.setHtml(html)
            self.about.verticalScrollBar().setValue(at)
            self._shown.update(about=html, about_of=(self.agent, self.step))
        failed = [s for s in steps if s.status.value in ("failed", "blocked")]
        s = next((s for s in failed if s.key == self.step), next((s for s in failed if s.status.value == "failed"), failed[0] if failed else None))
        why = self._no_retry(s.key) if s is not None else ""
        if s is not None:
            self.step = s.key
        self.btn_retry.setVisible(s is not None)
        self.btn_retry.setEnabled(s is not None and not why)
        self.btn_retry.setText(f"Try again: {s.title}" if s is not None else "Try this step again")
        self.why.setText(why)
        self.why.setVisible(bool(why))

    # ------------------------------------------------------------------ what is selected
    def choose(self, agent: str, step: str = "") -> None:
        self.agent, self.step, self._follow = agent, step, False
        self.graph.selected = step
        self.timeline.selected = agent
        self.graph.update()
        self.timeline.update()
        if self.watch is not None:
            row = next((i for i in range(self.agents.rowCount()) if self.agents.item(i, 0).text() == agent), -1)
            self.agents.blockSignals(True)
            self.agents.setCurrentCell(row, 0)
            self.agents.blockSignals(False)
        self._details()

    def _row(self, row: int) -> None:
        if row >= 0 and self.agents.item(row, 0) is not None:
            self.choose(self.agents.item(row, 0).text())

    def _node(self, key: str) -> None:
        n = next((n for n in self.graph.nodes if n.key == key), None)
        if n is not None:
            self.choose(n.agent if n.agent != YOU else "", key)


def _set(table, i: int, j: int, text: str, style: str | None = None, tooltip: str | None = None) -> None:
    """Only what changed, so a table that is refreshed while a run works does not flicker."""
    old = table.item(i, j)
    if old is None or old.text() != text or old.data(Qt.UserRole) != style:
        it = item(text, style, tooltip=tooltip or None)
        it.setData(Qt.UserRole, style)
        table.setItem(i, j, it)


def _part(title: str, xs: list[str]) -> str:
    return f"<p style='margin-bottom:0'><b>{escape(title)}</b></p>" + (f"<p style='margin-top:2px'>{escape(xs[0])}</p>" if len(xs) == 1 else f"<ul style='margin-top:2px'>{''.join(f'<li>{escape(x)}</li>' for x in xs)}</ul>") if xs else ""


def _scroll(w: QWidget) -> QScrollArea:
    s = QScrollArea()
    s.setWidgetResizable(True)
    s.setWidget(w)
    return s

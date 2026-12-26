"""Small reusable widgets."""
from __future__ import annotations

from html import escape

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QFrame, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QTextEdit, QWidget, QHeaderView, QAbstractItemView)

from .theme import STATUS_COLORS


# Qt guesses whether a text is HTML. Names, messages and documents from outside must never be: an image such as
# file://host/share/x.png makes Windows contact that host and offer it the user's sign-in.
def plain(text: str) -> str:
    """For tooltips and message boxes, which always guess: the text is shown as it is written."""
    return f"<span>{escape(text)}</span>".replace("\n", "<br>") if "<" in text else text


def plain_labels(root: QWidget) -> None:
    """Labels below `root` stop guessing. A label that shows HTML on purpose says so with Qt.RichText and escapes its values."""
    for label in root.findChildren(QLabel):
        if label.textFormat() == Qt.AutoText:
            label.setTextFormat(Qt.PlainText)


class TextView(QTextEdit):
    """Shows text. Never loads anything the text refers to."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)

    def loadResource(self, kind, url):  # noqa: N802 - Qt naming
        return None


class Card(QFrame):
    def __init__(self, label: str, value: str = "-", hint: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        self.value = QLabel(value)
        self.value.setObjectName("cardValue")
        self.label = QLabel(label)
        self.label.setObjectName("cardLabel")
        lay.addWidget(self.value)
        lay.addWidget(self.label)
        if hint:
            h = QLabel(hint)
            h.setObjectName("muted")
            h.setWordWrap(True)
            lay.addWidget(h)

    def set(self, value: str) -> None:
        self.value.setText(value)


def heading(text: str, sub: str = "") -> QWidget:
    w = QWidget()
    lay = QVBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 8)
    t = QLabel(text)
    t.setObjectName("h1")
    lay.addWidget(t)
    if sub:
        s = QLabel(sub)
        s.setObjectName("muted")
        s.setWordWrap(True)
        lay.addWidget(s)
    return w


def make_table(headers: list[str], stretch_last: bool = True) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().setVisible(False)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.SingleSelection)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setAlternatingRowColors(False)
    t.setWordWrap(False)
    hh = t.horizontalHeader()
    hh.setSectionResizeMode(QHeaderView.Fixed)
    if stretch_last:
        hh.setStretchLastSection(True)
    _fit_columns_later(t)
    return t


def _fit_columns_later(t: QTableWidget) -> None:
    """Columns as wide as their contents, measured once after a change. Qt's own mode (ResizeToContents) measures the whole
    column again for every single cell that is filled in, which takes seconds for a few hundred rows."""
    def fit() -> None:
        hh = t.horizontalHeader()
        stretched = hh.logicalIndex(hh.count() - 1) if hh.stretchLastSection() else -1
        for c in range(hh.count()):
            if c != stretched and hh.sectionResizeMode(c) == QHeaderView.Fixed:       # a page may have given a column another mode
                t.resizeColumnToContents(c)

    timer = QTimer(t)
    timer.setSingleShot(True)
    timer.setInterval(0)
    timer.timeout.connect(fit)
    model = t.model()
    for changed in (model.dataChanged, model.rowsInserted, model.rowsRemoved, model.columnsInserted, model.headerDataChanged, model.modelReset):
        changed.connect(lambda *_: timer.start())
    timer.start()


def item(text: str, status_key: str | None = None, tooltip: str | None = None) -> QTableWidgetItem:
    it = QTableWidgetItem(text)
    if status_key and status_key in STATUS_COLORS:
        bg, fg = STATUS_COLORS[status_key]
        it.setBackground(QBrush(QColor(bg)))
        it.setForeground(QBrush(QColor(fg)))
        it.setTextAlignment(Qt.AlignCenter)
    if tooltip:
        it.setToolTip(plain(tooltip))
    return it


def pretty(value: str) -> str:
    return value.replace("_", " ").capitalize()

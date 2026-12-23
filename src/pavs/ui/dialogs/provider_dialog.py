"""AI providers: address, model, key, fallback, and the confirmation that text may be sent there."""
from __future__ import annotations

from pydantic import ValidationError
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget)
from PySide6.QtCore import Qt

from ...app import AppContext
from ...domain.agents import LlmProviderConfig, ProviderType
from ...domain.errors import PavsError
from ...llm.registry import REGISTRY
from ..widgets import plain, plain_labels
from ..workers import run_in_background


class ProviderDialog(QDialog):
    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.cfg: LlmProviderConfig | None = None        # the stored one that is being edited; None = new
        self.setWindowTitle("AI providers")
        self.resize(880, 560)

        self.list = QListWidget()
        self.list.setFixedWidth(220)
        self.list.currentRowChanged.connect(self._selected)
        self.btn_new = QPushButton("New")
        self.btn_new.clicked.connect(self._new)
        self.btn_delete = QPushButton("Delete")
        self.btn_delete.setObjectName("danger")
        self.btn_delete.clicked.connect(self._delete)

        self.type = QComboBox()
        for info in REGISTRY.values():
            self.type.addItem(info.label, info.type.value)
        self.type.currentIndexChanged.connect(self._type_changed)
        self.name, self.url, self.key = QLineEdit(), QLineEdit(), QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        self.url.textChanged.connect(self._consent_state)
        self.model = QComboBox()
        self.model.setEditable(True)
        self.btn_models = QPushButton("Load models")
        self.btn_models.setToolTip("Asks the provider which models this key can use. No requirement text is sent.")
        self.btn_models.clicked.connect(self._load_models)
        self.context, self.output, self.timeout = QSpinBox(), QSpinBox(), QSpinBox()
        self.context.setRange(2_000, 2_000_000)
        self.context.setSingleStep(1_000)
        self.output.setRange(256, 16_000)
        self.output.setSingleStep(500)
        self.timeout.setRange(5, 1_800)
        self.context.setToolTip("How much the model can read at once. Text that does not fit is never cut off: it is split or reported.")
        self.fallback = QComboBox()
        self.fallback.setToolTip("Used only when the provider above cannot answer. The same text is then sent to this one.")
        self.enabled = QCheckBox("Enabled")
        self.default = QCheckBox("Preselect this provider")
        self.consent = QCheckBox()
        self.consent_text = QLabel()
        self.consent_text.setWordWrap(True)
        self.hint = QLabel()
        self.hint.setObjectName("muted")
        self.hint.setWordWrap(True)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.btn_test = QPushButton("Test connection")
        self.btn_test.setToolTip("Sends one fixed sentence. No requirement text is sent. This can cost a few tokens.")
        self.btn_test.clicked.connect(self._test)
        self.btn_save = QPushButton("Save")
        self.btn_save.setObjectName("primary")
        self.btn_save.clicked.connect(self._save)

        form = QFormLayout()
        form.addRow("Provider", self.type)
        form.addRow("", self.hint)
        form.addRow("Name", self.name)
        form.addRow("Address", self.url)
        form.addRow("API key", self.key)
        mrow = QHBoxLayout()
        mrow.addWidget(self.model, 1)
        mrow.addWidget(self.btn_models)
        form.addRow("Model", mrow)
        sizes = QHBoxLayout()
        for label, w in (("Context (tokens)", self.context), ("Answer (tokens)", self.output), ("Timeout (s)", self.timeout)):
            sizes.addWidget(QLabel(label))
            sizes.addWidget(w)
        sizes.addStretch(1)
        form.addRow("Limits", sizes)
        self.price_in, self.price_out, self.currency = QLineEdit(), QLineEdit(), QLineEdit("USD")
        prices = QHBoxLayout()
        for label, w in (("Text sent", self.price_in), ("Answer", self.price_out), ("Currency", self.currency)):
            prices.addWidget(QLabel(label))
            prices.addWidget(w)
            w.setMaximumWidth(90)
        for w in (self.price_in, self.price_out):
            w.setPlaceholderText("not known")
            w.setToolTip("From the price list of the provider. Only used to show what a run cost. Without a price only the tokens are shown.")
        prices.addStretch(1)
        form.addRow("Price per million tokens", prices)
        form.addRow("Fallback", self.fallback)
        flags = QHBoxLayout()
        flags.addWidget(self.enabled)
        flags.addWidget(self.default)
        flags.addStretch(1)
        form.addRow("", flags)
        crow = QHBoxLayout()
        crow.addWidget(self.consent, 0, Qt.AlignTop)
        crow.addWidget(self.consent_text, 1)
        form.addRow("Permission", crow)

        left = QVBoxLayout()
        left.addWidget(self.list, 1)
        lrow = QHBoxLayout()
        lrow.addWidget(self.btn_new)
        lrow.addWidget(self.btn_delete)
        left.addLayout(lrow)
        right = QVBoxLayout()
        right.addLayout(form)
        right.addWidget(self.status)
        right.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addWidget(self.btn_test)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_save)
        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(self.reject)
        buttons.addWidget(close)
        right.addLayout(buttons)
        lay = QHBoxLayout(self)
        lay.addLayout(left)
        lay.addLayout(right, 1)
        plain_labels(self)
        self._reload()

    # ------------------------------------------------------------------ list
    def _reload(self, select: str | None = None) -> None:
        self.list.blockSignals(True)
        self.list.clear()
        for p in self.ctx.llm.list():
            it = QListWidgetItem(p.name + ("" if p.usable else "  (not ready)"))
            it.setData(Qt.UserRole, p.id)
            self.list.addItem(it)
        self.list.blockSignals(False)
        rows = [i for i in range(self.list.count()) if self.list.item(i).data(Qt.UserRole) == select]
        if self.list.count():
            self.list.setCurrentRow(rows[0] if rows else 0)
            self._selected(self.list.currentRow())
        else:
            self._new()

    def _selected(self, row: int) -> None:
        if row >= 0:
            self._show(self.ctx.llm.get(self.list.item(row).data(Qt.UserRole)))

    def _new(self) -> None:
        self.list.blockSignals(True)
        self.list.setCurrentRow(-1)
        self.list.blockSignals(False)
        self._show(None)

    def _show(self, cfg: LlmProviderConfig | None) -> None:
        self.cfg = cfg
        self.status.clear()
        self.key.clear()
        self.btn_delete.setEnabled(cfg is not None)
        self.fallback.clear()
        self.fallback.addItem("none", None)
        for p in self.ctx.llm.list():
            if cfg is None or p.id != cfg.id:
                self.fallback.addItem(p.name, p.id)
        self.type.blockSignals(True)
        self.type.setCurrentIndex(self.type.findData((cfg.type if cfg else ProviderType.ANTHROPIC).value))
        self.type.blockSignals(False)
        self.enabled.setChecked(cfg.enabled if cfg else True)
        self.default.setChecked(cfg.is_default if cfg else not self.ctx.llm.list())
        for w, v in ((self.price_in, cfg.price_in if cfg else None), (self.price_out, cfg.price_out if cfg else None)):
            w.setText("" if v is None else f"{v:g}")
        self.currency.setText(cfg.currency if cfg else "USD")
        if cfg is None:
            self._type_changed()
            return
        self.hint.setText(REGISTRY[cfg.type].hint)
        self.name.setText(cfg.name)
        self.url.setText(cfg.base_url)
        self.model.clear()
        self.model.setEditText(cfg.model)
        self._sizes(cfg.context_tokens, cfg.max_output_tokens, int(cfg.timeout_seconds))
        self.fallback.setCurrentIndex(max(self.fallback.findData(cfg.fallback_id), 0))
        self.key.setPlaceholderText("saved - leave empty to keep it" if self.ctx.llm.has_key(cfg.id) else "no key saved")
        self._consent_state()

    def _sizes(self, context: int, output: int, timeout: int) -> None:
        self.context.setValue(context)
        self.output.setValue(output)
        self.timeout.setValue(timeout)

    def _type_changed(self) -> None:
        info = REGISTRY[ProviderType(self.type.currentData())]
        self.hint.setText(info.hint)
        self.name.setText(info.label)
        self.url.setText(info.base_url)
        self.model.clear()
        self.model.setEditText(info.default_model)
        self.key.setPlaceholderText("needed" if info.needs_key else "optional")
        self._sizes(info.context_tokens, min(16_000, info.context_tokens // 4), 600 if info.type == ProviderType.OLLAMA else 180)
        self._consent_state()

    def _consent_state(self) -> None:
        """A confirmation belongs to one address. Another address needs a new one."""
        url = self.url.text().strip().rstrip("/")
        try:
            local = LlmProviderConfig(name="x", type=self.type.currentData(), base_url=url).is_local
        except ValidationError:
            local = False
        given = self.cfg is not None and self.cfg.consent_at is not None and self.cfg.base_url == url and self.cfg.type == self.type.currentData()
        self.consent.setVisible(not local)
        self.consent.setEnabled(not given)
        self.consent.setChecked(given)
        if local:
            self.consent_text.setText("This address is on this computer: no text leaves it, no permission is needed.")
        elif given:
            self.consent_text.setText(f"Allowed by {self.cfg.consent_by} on {self.cfg.consent_at:%Y-%m-%d}. Delete the provider to withdraw it.")
        else:
            self.consent_text.setText(f"I may send requirement text, the names of roles, types, fields and statuses, and test results to {url or 'this address'}, "
                                      "and my company's rules allow it. Without this tick the provider cannot be used.")

    # ------------------------------------------------------------------ actions
    def _collect(self) -> LlmProviderConfig | None:
        try:
            prices = [float(w.text().strip().replace(",", ".")) if w.text().strip() else None for w in (self.price_in, self.price_out)]
        except ValueError:
            self._say("Enter each price as a number, for example 4 or 0.5.", False)
            return None
        if (prices[0] is None) != (prices[1] is None):
            self._say("Enter both prices, or neither.", False)
            return None
        try:
            return LlmProviderConfig(**({"id": self.cfg.id} if self.cfg else {}), name=self.name.text(), type=self.type.currentData(), base_url=self.url.text(),
                                     model=self.model.currentText().strip(), enabled=self.enabled.isChecked(), is_default=self.default.isChecked(),
                                     fallback_id=self.fallback.currentData(), context_tokens=self.context.value(), max_output_tokens=self.output.value(),
                                     timeout_seconds=self.timeout.value(), price_in=prices[0], price_out=prices[1], currency=self.currency.text().strip().upper())
        except ValidationError as exc:
            self._say("; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors()), False)
            return None

    def _say(self, text: str, ok: bool) -> None:
        self.status.setStyleSheet("color: #1e7a3c" if ok else "color: #b42318")
        self.status.setText(text)

    def _save(self) -> None:
        cfg = self._collect()
        if cfg is None:
            return
        try:
            saved = self.ctx.llm.save(cfg, self.key.text(), consent=self.consent.isChecked())
        except PavsError as exc:
            self._say(str(exc), False)
            return
        self._reload(saved.id)
        self._say("Saved." if saved.usable else "Saved, but not ready: " + ("choose a model." if not saved.model else "it is switched off." if not saved.enabled else
                  "tick the permission to use it."), saved.usable)

    def _delete(self) -> None:
        if self.cfg is None or QMessageBox.question(self, "Delete AI provider", plain(f"Delete '{self.cfg.name}' and its saved key?")) != QMessageBox.Yes:
            return
        try:
            self.ctx.llm.delete(self.cfg.id)
        except PavsError as exc:
            self._say(str(exc), False)
            return
        self._reload()

    def _background(self, text: str, work, done) -> None:
        self._say(text, True)
        for b in (self.btn_models, self.btn_test, self.btn_save):
            b.setEnabled(False)

        def finished():
            for b in (self.btn_models, self.btn_test, self.btn_save):
                b.setEnabled(True)
        run_in_background(work, done, lambda m: self._say(m.split(": ", 1)[-1], False), on_finished=finished)

    def _load_models(self) -> None:
        cfg, key = self._collect(), self.key.text()
        if cfg is None:
            return

        def done(names):
            current = self.model.currentText()
            self.model.clear()
            self.model.addItems(names)
            self.model.setEditText(current if current or not names else names[0])
            self._say(f"{len(names)} model(s) available." if names else "The provider listed no models. Type the model name.", bool(names))
        self._background("Asking for the models...", lambda _p: self.ctx.llm.models(cfg, key), done)

    def _test(self) -> None:
        cfg, key = self._collect(), self.key.text()
        if cfg is not None:
            self._background("Testing...", lambda _p: self.ctx.llm.test(cfg, key), lambda m: self._say(m, True))

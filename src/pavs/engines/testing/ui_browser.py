"""Browser Automation: a person signs in, then this module looks at Work Item and document pages without changing anything.

How "read-only" is enforced here, not only promised:
- The person types the password into Polarion's own page. This module only asks whether the login form is still there; it
  never reads, fills or photographs it. The browser profile is temporary and disappears when the window closes.
- There is one function that clicks (`_open_menu`), and it only accepts the '+' picture beside the title. An open menu is
  closed by an event sent to the page itself, so no entry can be hit. No key is ever pressed.
- After the sign-in every request passes `may_change`. Requests that could change something are not sent, even if the
  person at the window presses Save. Polarion itself still remembers the last visited page of the user.
- Documents open in Polarion's editor, so on a document page nothing is clicked at all.

Structure of the pages: read from a real Polarion 2606. If a page is built differently (another release, another form),
the result is "unknown layout" and no check draws a conclusion from it.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from ...domain.browser import UiField, UiInspection, UiLink, UiMenu, UiPage, UiPageState, UiShot, UiTarget, UiTargetKind
from ...domain.errors import ConfigurationError, PavsError
from ...domain.models import utcnow
from ...domain.tasks import Permission, require
from ...infra.redaction import scrub
from .browser import LOGIN_FORM, NAV_TIMEOUT_MS, launch

PORTAL = "#gwt-debug-polarion-PortalBase-BasePanelPageContainer, .polarion-content-container"     # only there after the sign-in
PLUS = "img[src*='/create_link.']"                                                              # the '+' beside the title
log = logging.getLogger(__name__)
PAGE_TIMEOUT_S = 60
MENU_TIMEOUT_S = 8
POLL_MS = 500
VIEWPORT = {"width": 1500, "height": 950}

Report = Callable[[str, int], None]     # raises when the user pressed Stop


class BrowserProblem(PavsError):
    """The browser could not be used. The message says what to do."""


# ---------------------------------------------------------------- the request guard
_WRITE = re.compile(r"(?:Save|Delete|Remove|Revoke|Renew|Upload|Import|Persist|Reopen|Close|Convert|Mark|Unmark|Merge|Execute|Duplicate|Update|Create|"
                    r"Modify|Reset|Refresh|Reload|Copy|Move|Setup|Publish|Resolve|Freeze|Replace|Insert|Authorize|WidgetAction|(?:^|\$)Run)(?![a-z])")
_READ_CLASS = re.compile(r"^(?:Load|Get|Fetch|Can|Validate|Check)|^(?:QuickCreate(?:Config|Page)Request|CreateFormRequest|CreateSpacePermissionRequest)$")
_WRITE_METHOD = re.compile(r"^(?:save|delete|remove|create|update|set|perform|do|execute|run|import|move|add|copy|store|persist|submit|apply|start|stop|"
                           r"commit|insert|replace|reset|clear|send|register|rename|approve|sign|link|unlink|mark|unmark|merge|reuse|upload|lock|unlock)(?=[A-Z]|$)")
_HARMLESS_METHOD = {"saveUICustomizationData"}          # Polarion's own memory of the last page and the column widths
_CLASS = re.compile(r"^com\.polarion\.[\w.$]*?([A-Z][\w$]*)/\d+$")
_SERVICE = re.compile(r"^com\.polarion\.[\w.]*Service$")


def may_change(method: str, url: str, body: str | None) -> str | None:
    """The name of what this request would do if it could change something, else None. When in doubt it could."""
    if method in ("GET", "HEAD", "OPTIONS"):
        return None
    path = urlparse(url).path
    if method != "POST" or "/gwt/" not in path:
        return f"{method} {path}"
    parts = (body or "").split("|")                     # GWT-RPC: names of classes and methods are plain text between bars
    services = [i for i, p in enumerate(parts) if _SERVICE.match(p)]
    if not services:                                    # the request for the XSRF token has another service name
        return None if path.endswith("/xsrf") else f"POST {path}"
    call = parts[services[0] + 1] if services[0] + 1 < len(parts) else ""
    if call not in _HARMLESS_METHOD and _WRITE_METHOD.match(call):
        return f"{parts[services[0]].rsplit('.', 1)[-1]}.{call}"
    for p in parts:
        m = _CLASS.match(p)
        name = m.group(1) if m else ""
        if re.search(r"(?:Request|Command|Action|Operation)$", name) and _WRITE.search(name) and not _READ_CLASS.search(name.rsplit("$", 1)[-1]):
            return name
    return None


# ---------------------------------------------------------------- what is read from a page (JavaScript, returns plain data)
_JS_COMMON = r"""
const vis = e => !!e && e.offsetWidth > 0 && e.offsetHeight > 0;
const txt = (e, n) => (e ? (e.innerText || '') : '').replace(/[\u200b\ufeff]/g, '').replace(/\s+/g, ' ').trim().slice(0, n || 300);
const label = s => s.replace(/^\*\s*/, '').replace(/\s*:$/, '');
const messages = () => { const out = [];
  document.querySelectorAll('[class*="ErrorMessage"],[class*="WarningMessage"],[class*="ValidationPanel-message"],[class*="InfoPanel-Red"]').forEach(e => {
    const t = txt(e); if (vis(e) && t && !out.includes(t) && !/^license will expire/i.test(t)) out.push(t);   // that notice is about the server, not the page
  }); return out; };
const content = () => { const c = document.querySelector('.polarion-content-container'); return c ? (c.innerText || '') : ''; };
const valueOf = e => { const i = [...e.querySelectorAll('input')].find(x => vis(x) && ['text', ''].includes(x.getAttribute('type') || '')); return i ? String(i.value).slice(0, 300) : txt(e); };
"""
READ_ITEM = "() => {" + _JS_COMMON + r"""
const head = document.querySelector('.polarion-WorkItem-TitleSection');
const above = head && head.querySelector('#WorkItemPreview_header');
const title = head && head.querySelector('.polarion-WorkItem-Title');
const idOf = a => { const m = /[?&]id=([^&]+)/.exec(a.getAttribute('href') || ''); return m ? decodeURIComponent(m[1]) : ''; };
const links = [], fields = [];
if (head) head.querySelectorAll('a[href*="workitem?id="]').forEach(a => {
  if (title && title.contains(a) || !vis(a)) return;
  const id = idOf(a), t = a.querySelector('[title]'), tip = (t ? t.getAttribute('title') : a.getAttribute('title')) || '';
  const at = tip.indexOf(': ' + id);
  links.push({side: above && above.contains(a) ? 'above' : 'below', role: at > 0 ? tip.slice(0, at) : '', item: id, title: at > 0 ? tip.slice(at + 2) : tip}); });
const table = document.querySelector('#FIELD_linkedWorkItems');
if (table) table.querySelectorAll('.polarion-LinkedWorkItems-DataRow').forEach(r => {
  const cells = [...r.cells], n = cells.findIndex(c => c.querySelector('a[href*="workitem?id="]')); if (n < 0) return;
  links.push({side: 'table', role: n > 0 ? txt(cells[n - 1]) : '', item: idOf(cells[n].querySelector('a[href*="workitem?id="]')), title: txt(cells[n])}); });
document.querySelectorAll('[id^="FIELD_"]').forEach(e => {
  const id = e.id.slice(6), lab = document.getElementById('LABEL_' + id);
  if (lab) { if (vis(lab)) fields.push({id, label: label(txt(lab)), value: valueOf(e), panel: false}); return; }
  const box = e.closest('.polarion-JSPreviewPanel-PanelFixed'), bar = box && box.previousElementSibling, t = bar && bar.querySelector('.polarion-JSPreviewPanel-TitleTd');
  if (vis(t)) fields.push({id, label: txt(t), value: txt(e), panel: true}); });
const type = fields.find(f => f.id === 'type');
return {known: vis(head) && !!above && vis(title), title: txt(title), page: document.title, links, fields, type: type ? type.value : '',
  table: vis(table), plus: head ? [...head.querySelectorAll("img[src*='/create_link.']")].filter(vis).map(i => above && above.contains(i) ? 'above' : 'below') : [],
  editing: [...document.querySelectorAll('[id^="FIELD_"] input,[id^="FIELD_"] textarea')].some(i => vis(i) && !i.closest('#FIELD_comments')),
  messages: messages(), text: content()};
}"""
READ_DOCUMENT = "() => {" + _JS_COMMON + r"""
const f = document.querySelector('iframe.polarion-dle-RichTextArea'); let d = null; try { d = f && f.contentDocument; } catch (e) { d = null; }
const fields = [], items = [], headings = [];
document.querySelectorAll('#gwt-debug-polarion-dle-Sidebar-Section-Fields [id^="FIELD_"]').forEach(e => {
  const lab = document.getElementById('LABEL_' + e.id.slice(6)); if (vis(lab)) fields.push({id: e.id.slice(6), label: label(txt(lab)), value: valueOf(e), panel: false}); });
if (d && d.body) { d.querySelectorAll('h1,h2,h3,h4,h5,h6').forEach(h => { const t = txt(h); if (t) headings.push(h.tagName + ' ' + t); });
  d.querySelectorAll('[id*="name=module-workitem;"]').forEach(e => { const m = /[;|]params=(?:[^|]*\|)?id=([^|;\s]+)/.exec(e.id); if (m) items.push(m[1] + (e.title ? ' (' + e.title.split(':')[0] + ')' : '')); }); }
return {known: vis(f) && !!d && !!d.body, title: d && d.title || '', page: document.title, fields, items, headings, messages: messages(), text: content(), size: d && d.body ? d.body.innerHTML.length : 0};
}"""
READ_MENU = "() => [...document.querySelectorAll('.polarion-ContextMenuItem-Css')].filter(e => e.offsetWidth > 0).map(e => (e.querySelector('.polarion-ContextMenuItem-Content') || e).innerText.replace(/\\s+/g, ' ').trim())"
CLOSE_MENU = "() => { for (const t of ['mousedown', 'mouseup', 'click']) document.body.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true, view: window})); }"


# ---------------------------------------------------------------- the inspection
@dataclass
class UiInspector:
    headless: bool = False              # a person has to see the window to sign in
    person: Callable | None = None      # tests only: stands in for the person, gets the page with the login form
    sign_in_timeout_s: float = 300

    def inspect(self, base_url: str, project_id: str, targets: list[UiTarget], folder: Path, *, verify_tls: bool = True,
                report: Report | None = None, refused: Callable[[str], bool] | None = None) -> UiInspection:
        """Blocking. `refused(url)`: servers that must never be contacted, also not through a redirect."""
        require(Permission.BROWSER)
        report = report or (lambda m, p: None)
        try:
            from playwright.sync_api import Error as PlaywrightError
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise BrowserProblem("Playwright is not installed, so the browser cannot be used. Install it with: pip install playwright") from None
        base = base_url.rstrip("/")
        out = UiInspection()
        folder.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as pw:
            browser, out.browser, errors = launch(pw, headless=self.headless)
            if browser is None:
                raise BrowserProblem("No browser could be started. Install Microsoft Edge or Google Chrome. " + " | ".join(errors))
            try:
                out.browser += f" {browser.version}"
                context = browser.new_context(ignore_https_errors=not verify_tls, viewport=VIEWPORT, service_workers="block")
                guard = _Guard(out, refused or (lambda u: False))
                context.route("**/*", guard.decide)
                page = context.new_page()
                page.set_default_timeout(NAV_TIMEOUT_MS)
                self._sign_in(page, base, project_id, report)
                guard.signed_in = True
                out.user = page.evaluate("() => { const e = document.querySelector('.userLabel'); return e ? e.innerText.trim().slice(0, 80) : ''; }")
                shots = _Shots(folder)
                for i, t in enumerate(targets):
                    report(f"Browser: looking at {t.label}", 10 + int(85 * i / max(len(targets), 1)))
                    out.pages.append(self._page(page, base, project_id, t, shots, report))
            except PlaywrightError as exc:
                if not browser.is_connected() or "has been closed" in str(exc):
                    raise BrowserProblem("The browser window was closed before the inspection was finished. Press Resume to start it again.") from None
                raise BrowserProblem(f"The browser reported a problem: {scrub(str(exc).splitlines()[0][:200])}") from None
            finally:
                report("Browser: closing the window (a busy computer needs up to a minute for this)", 96)
                try:
                    browser.close()
                except Exception:        # what was read stays valid, whatever happens while closing
                    log.info("the browser did not close cleanly", exc_info=True)
        out.finished_at = utcnow()
        return out

    # ------------------------------------------------------------------ the sign-in
    def _sign_in(self, page, base: str, project_id: str, report: Report) -> None:
        report("Browser: opening Polarion", 2)
        resp = page.goto(f"{base}/#/project/{project_id}/", wait_until="load")
        if resp is not None and resp.status >= 400:
            raise BrowserProblem(f"Polarion answered with HTTP {resp.status} in the browser, so there is no page to sign in on.")
        if self.person is not None:
            self.person(page)
        end = time.monotonic() + self.sign_in_timeout_s
        while not self._signed_in(page, base):
            left = int(end - time.monotonic())
            if left <= 0:
                raise BrowserProblem("Nobody signed in to Polarion in the browser window in time. Press Resume to open it again.")
            report(f"Browser: please sign in to Polarion in the browser window ({left // 60}:{left % 60:02d} left)", 5)
            page.wait_for_timeout(POLL_MS)

    @staticmethod
    def _signed_in(page, base: str) -> bool:
        """The page may be leaving for another one at this very moment: then the answer is simply 'not yet'."""
        from playwright.sync_api import Error as PlaywrightError
        try:
            return page.url.startswith(base) and page.locator(LOGIN_FORM).count() == 0 and page.locator(PORTAL).count() > 0
        except PlaywrightError:
            if page.is_closed():
                raise
            return False

    # ------------------------------------------------------------------ one page
    def _page(self, page, base: str, project_id: str, target: UiTarget, shots: "_Shots", report: Report) -> UiPage:
        out = UiPage(target=target, url=target.url(base, project_id))
        note = lambda text: out.js_errors.append(scrub(text[:200]) or "")  # noqa: E731
        on_error = lambda e: note(str(e))  # noqa: E731
        on_console = lambda m: note(m.text) if m.type == "error" else None  # noqa: E731
        page.on("pageerror", on_error)
        page.on("console", on_console)
        try:
            data = self._open(page, base, out, report)
            if data is not None:
                self._read(page, out, data, shots, report)
        finally:
            page.remove_listener("pageerror", on_error)
            page.remove_listener("console", on_console)
        out.js_errors = list(dict.fromkeys(out.js_errors))[:10]
        return out

    def _open(self, page, base: str, out: UiPage, report: Report) -> dict | None:
        """Wait until the page stops changing. None: it could not be read, and `out` says why."""
        item = out.target.kind == UiTargetKind.WORK_ITEM
        name = out.target.ref if item else out.target.ref.split("/", 1)[1]
        page.goto("about:blank")                        # otherwise the previous Work Item could be read by mistake
        page.goto(out.url, wait_until="load")
        start, last, same = time.monotonic(), None, 0
        while True:
            report(f"Browser: looking at {out.target.label}", 10)
            page.wait_for_timeout(POLL_MS)
            if page.locator(LOGIN_FORM).count():
                raise BrowserProblem("Polarion asked for the sign-in again. Press Resume and sign in once more.")
            data = page.evaluate(READ_ITEM if item else READ_DOCUMENT)
            same = same + 1 if data == last else 0
            last, waited = data, time.monotonic() - start
            loaded = data["known"] and (data["fields"] or data.get("size")) and (name in data["title"] or name in data["page"])
            if loaded and same >= 2:
                return data
            if not data["known"] and same >= 6 and waited > 6 and page.title().lower().startswith("unknown path"):
                out.state, out.problem = UiPageState.NOT_FOUND, _last_line(data["text"]) or "Polarion does not know this address."
                return None
            if waited > PAGE_TIMEOUT_S:
                text = _last_line(data["text"])
                if data["known"] or not text or text.lower().startswith("loading"):
                    out.state, out.problem = UiPageState.TIMEOUT, f"the page was not complete after {PAGE_TIMEOUT_S} seconds"
                else:
                    out.state, out.problem = UiPageState.UNKNOWN_LAYOUT, "the page is not built the way this program knows (checked with Polarion 2606)"
                return None

    def _read(self, page, out: UiPage, data: dict, shots: "_Shots", report: Report) -> None:
        out.state, out.title, out.messages = UiPageState.OK, data["title"] or data["page"], data["messages"]
        out.fields = [UiField(**f) for f in data["fields"]]
        out.shots.append(shots.take(page, f"{out.target.label}: the page as opened"))
        if out.target.kind == UiTargetKind.DOCUMENT:
            out.headings, out.items = data["headings"][:200], data["items"][:1000]
            return
        out.type, out.has_link_table = data["type"], data["table"]
        out.links = [UiLink(**x) for x in data["links"]]
        for side in ("above", "below"):
            report(f"Browser: looking at the '+' menu {side} the title of {out.target.label}", 10)
            out.menus.append(self._menu(page, out, side, data["plus"], shots))
        if out.has_link_table:
            page.locator("#FIELD_linkedWorkItems").scroll_into_view_if_needed()
            out.shots.append(shots.take(page, f"{out.target.label}: the Linked Work Items table"))
        out.edit_mode = page.evaluate(READ_ITEM)["editing"]

    def _menu(self, page, out: UiPage, side: str, plus: list[str], shots: "_Shots") -> UiMenu:
        from playwright.sync_api import Error as PlaywrightError
        m = UiMenu(side=side, shown=side in plus)
        if not m.shown:
            m.problem = "no '+' is shown here for this user"
            return m
        if page.evaluate(READ_MENU):
            m.problem = "another menu was already open"
            return m
        try:
            self._open_menu(page, plus.index(side))
        except PlaywrightError as exc:
            if page.is_closed():
                raise
            m.problem = f"the '+' could not be clicked: {str(exc).splitlines()[0][:120]}"
            return m
        end = time.monotonic() + MENU_TIMEOUT_S
        while time.monotonic() < end:
            page.wait_for_timeout(250)
            entries = page.evaluate(READ_MENU)
            if entries and entries == m.entries:        # the same twice: the menu is complete
                m.opened = True
                break
            m.entries = entries
        if not m.opened:
            m.problem = "the menu did not open"
        else:
            out.shots.append(shots.take(page, f"{out.target.label}: the '+' menu {side} the title"))
        page.evaluate(CLOSE_MENU)
        page.wait_for_timeout(400)
        m.closed = not page.evaluate(READ_MENU)
        if not m.closed:
            m.problem = "the menu stayed open; the page was loaded again to close it"
            page.goto("about:blank")
            page.goto(out.url, wait_until="load")
            page.wait_for_selector(".polarion-WorkItem-TitleSection " + PLUS, timeout=PAGE_TIMEOUT_S * 1000)
        return m

    @staticmethod
    def _open_menu(page, index: int) -> None:
        """The only click in this module."""
        plus = page.locator(".polarion-WorkItem-TitleSection " + PLUS + ":visible").nth(index)
        if not plus.evaluate("e => e.tagName === 'IMG' && /\\/create_link\\.\\w+(\\?|$)/.test(e.src)"):
            raise ConfigurationError("Refused to click: this is not the '+' beside the title.")
        plus.click(timeout=5000)


class _Guard:
    """Sees every request of the window. Before the sign-in only refused servers matter: the sign-in itself is a request."""

    def __init__(self, out: UiInspection, refused: Callable[[str], bool]) -> None:
        self.out, self.refused, self.signed_in = out, refused, False

    def decide(self, route, request) -> None:
        name = None
        if request.url.startswith("http") and self.refused(request.url):
            name = f"request to the excluded server {urlparse(request.url).hostname}"
        elif self.signed_in and request.method not in ("GET", "HEAD", "OPTIONS"):
            name = may_change(request.method, request.url, request.post_data)
        if name is None:
            route.continue_()
            return
        if name not in self.out.stopped_requests:
            self.out.stopped_requests.append(name)
        route.abort("blockedbyclient")


class _Shots:
    def __init__(self, folder: Path) -> None:
        self.folder, self.n = folder, 0

    def take(self, page, caption: str) -> UiShot:
        self.n += 1
        name = f"{self.n:02d}.png"
        data = page.screenshot(path=str(self.folder / name))
        return UiShot(file=name, caption=caption, sha256=hashlib.sha256(data).hexdigest())


def _last_line(text: str) -> str:
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    return scrub(lines[-1][:200]) or "" if lines else ""

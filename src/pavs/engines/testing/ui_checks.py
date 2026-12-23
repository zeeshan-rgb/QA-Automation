"""Checks on what the user sees, decided from the facts the browser agent collected. No browser is used here.

A check only counts pages that were really read. A page that did not load, or that is built in an unknown way, blocks the
check: it never makes it pass or fail.
"""
from __future__ import annotations

from difflib import get_close_matches

from ...domain.browser import UiInspection, UiLink, UiMenu, UiPage, UiPageState, UiTargetKind
from ...domain.enums import TestStatus
from ...domain.requirements import CheckKind, CheckSpec, Expectation, TestCase
from ...domain.testing import CheckResult, Severity
from .view import ConfigView, norm

GROUP = "Browser"
MECHANISM = "browser, signed in by hand"
SIDES = ("above", "below", "table")
MENUS = ("above", "below", "any")
NO_PAGES = "Start the test in the AI Workspace and name a Work Item or a document under 'Pages to look at'."
P, F, PP, B = TestStatus.PASS, TestStatus.FAIL, TestStatus.PARTIAL_PASS, TestStatus.BLOCKED


def why_not(spec: CheckSpec) -> str:
    """Why a check cannot be evaluated at all, whatever the pages show."""
    t = spec.target
    if spec.expect not in (Expectation.PRESENT, Expectation.ABSENT):
        return f"'{spec.expect.value}' is not possible here; use present or absent"
    if spec.kind == CheckKind.UI_MENU_ENTRY:
        return "" if t.get("menu", "any") in MENUS and t.get("entry") else f"needs menu ({', '.join(MENUS)}) and entry"
    if spec.kind == CheckKind.UI_LINK_SHOWN:
        return "" if t.get("side") in SIDES and (t.get("link_role") or t.get("linked_item")) else f"needs side ({', '.join(SIDES)}) and link_role or linked_item"
    return "" if t.get("field") else "needs field"


def evaluate(tc: TestCase, ui: UiInspection | None, view: ConfigView) -> CheckResult:
    spec, t = tc.check, tc.check.target
    want = spec.expect == Expectation.PRESENT

    def result(status: TestStatus, actual: str, evidence: list[str]) -> CheckResult:
        return CheckResult(check_id=tc.id, group="Requirements", name=tc.title, status=status, requirement_id=tc.requirement_id,
                           criterion=tc.criterion, expected=_expected(spec), actual=actual, mechanism=MECHANISM, evidence=evidence)
    bad = why_not(spec)
    if bad:
        return result(B, "not checked: the check is incomplete", [bad])
    if ui is None:
        return result(B, "not checked: no page was opened in the browser", [NO_PAGES])
    pages, skipped = _pages(ui, spec, view)
    head = [f"{ui.browser}, signed in as {ui.user or 'an unknown user'}"]
    if not pages:
        return result(B, "not checked: none of the opened pages fits this check", head + (skipped or ["No page of this kind was opened."]))
    judge = {CheckKind.UI_MENU_ENTRY: _menu_entry, CheckKind.UI_LINK_SHOWN: _link, CheckKind.UI_FIELD_SHOWN: _field}[spec.kind]
    found = [(p, *judge(p, t, want, view)) for p in pages]
    evidence = head + [f"{p.target.label}: {text}" for p, _s, text in found] + skipped
    evidence += [f"screenshot {s.file}: {s.caption}" for p, _s, _t in found for s in _shots(p, spec)]
    states = [s for _p, s, _t in found if s is not None]
    if not states:
        return result(B, "not checked: the opened pages do not show anything this check could be decided on", evidence)
    if F in states:
        wrong = next(text for _p, s, text in found if s == F)
        return result(F, wrong, evidence)
    if B in states:
        return result(B, "not checked: a page could not be read completely", evidence)
    return result(PP if PP in states else P, next(text for _p, s, text in found if s == (PP if PP in states else P)), evidence)


# ---------------------------------------------------------------- which pages count
def _pages(ui: UiInspection, spec: CheckSpec, view: ConfigView) -> tuple[list[UiPage], list[str]]:
    t, out, skipped = spec.target, [], []
    names = None
    if t.get("type"):
        tid = view.resolve_type(t["type"])
        hit = next((x for x in view.types() if x["id"] == tid), None)
        names = {norm(t["type"]), norm(tid)} | ({norm(hit.get("name"))} if hit else set()) - {""}
    for p in ui.pages:
        document = p.target.kind == UiTargetKind.DOCUMENT
        if t.get("item") and (document or norm(p.target.ref) != norm(t["item"])):
            continue
        if t.get("document") and (not document or norm(t["document"]) not in (norm(p.target.ref), norm(p.target.label), norm(p.target.ref.split("/", 1)[1]))):
            continue
        if document and (spec.kind != CheckKind.UI_FIELD_SHOWN or names is not None):
            continue
        if not document and p.state == UiPageState.OK and names is not None and norm(p.type) not in names:
            skipped.append(f"{p.target.label}: not used, its type is " + (f"'{p.type}'" if p.type else "not shown on the page"))
            continue
        if p.state != UiPageState.OK:
            skipped.append(f"{p.target.label}: not used, {p.problem or p.state.value}")
            continue
        out.append(p)
    return out, skipped


def _shots(p: UiPage, spec: CheckSpec) -> list:
    if spec.kind == CheckKind.UI_MENU_ENTRY:
        side = spec.target.get("menu", "any")
        return [s for s in p.shots if "'+' menu" in s.caption and (side == "any" or f" {side} " in s.caption)] or p.shots[:1]
    if spec.kind == CheckKind.UI_LINK_SHOWN and spec.target["side"] == "table":
        return [s for s in p.shots if "table" in s.caption] or p.shots[:1]
    return p.shots[:1]


# ---------------------------------------------------------------- one check on one page -> (verdict or None, what was seen)
def _menu_entry(p: UiPage, t: dict, want: bool, view: ConfigView):
    side, entry = t.get("menu", "any"), t["entry"]
    menus = [m for m in (p.menu(s) for s in (("above", "below") if side == "any" else (side,))) if m is not None]
    where = "the '+' menus" if side == "any" else f"the '+' menu {side} the title"
    unread = [m for m in menus if m.shown and not m.opened]
    hit = next((m for m in menus if any(norm(e) == norm(entry) for e in m.entries)), None)
    if hit is not None:
        return (P if want else F), f"'{entry}' is offered in the '+' menu {hit.side} the title"
    if unread or not menus:
        return B, f"{where} could not be read: {unread[0].problem if unread else 'not looked at'}"
    offered = [e for m in menus for e in m.entries]
    if not any(m.shown for m in menus):
        text = f"no '+' is shown {'beside' if side == 'any' else side} the title for this user, so '{entry}' is not offered"
        return (F, text) if want else (PP, text + ". Another user may see one")
    like = get_close_matches(norm(entry), {norm(e): e for e in offered}, n=2, cutoff=0.6)
    near = [e for e in offered if norm(e) in like]
    return (F if want else P), f"'{entry}' is not in {where}; offered: {', '.join(offered)}" + (f"; similar: {', '.join(near)}" if near and want else "")


def _link(p: UiPage, t: dict, want: bool, view: ConfigView):
    side, item = t["side"], t.get("linked_item")
    role, names = t.get("link_role"), set()
    if role:
        r = view.resolve_link_role(role)
        names = {norm(role)} | ({norm(r["id"]), norm(r.get("name")), norm(r.get("opposite_name"))} - {""} if r else set())
    fits = lambda x: (not role or norm(x.role) in names) and (not item or norm(x.item) == norm(item))  # noqa: E731
    seen = [x for x in p.links if fits(x)]
    here, elsewhere = [x for x in seen if x.side == side], [x for x in seen if x.side != side]
    what = " ".join(x for x in (f"'{role}'" if role else "", f"to {item}" if item else "") if x)
    place = "in the Linked Work Items table" if side == "table" else f"{side} the title"
    if side == "table" and not p.has_link_table:
        return (F, "the page shows no Linked Work Items table") if want else (PP, "the page shows no Linked Work Items table at all")
    if here:
        return (P if want else F), f"link {what} is shown {place}: {_list(here)}"
    if elsewhere:
        return (F if want else P), f"link {what} is not shown {place}, but {'above the title' if elsewhere[0].side == 'above' else 'below the title' if elsewhere[0].side == 'below' else 'in the table'}: {_list(elsewhere)}"
    if item and want:
        return F, f"no link {what} is shown on the page"
    return None, f"the item has no link {what}, so its place cannot be seen"


def _field(p: UiPage, t: dict, want: bool, view: ConfigView):
    name, value = t["field"], t.get("value")
    f = view.resolve_field(name)
    names = {norm(name)} | ({norm(f["id"]), norm(f.get("name"))} - {""} if f else set())
    hit = next((x for x in p.fields if norm(x.id) in names or norm(x.label) in names), None)
    what = "section" if hit and hit.panel else "field"
    if hit is None:
        shown = ", ".join(x.label for x in p.fields)
        return (F if want else P), f"'{name}' is not shown; shown are: {shown}"
    if value:
        same = norm(hit.value) == norm(str(value))
        return (P if same == want else F), f"{what} '{hit.label}' shows '{hit.value or '(empty)'}'"
    return (P if want else F), f"{what} '{hit.label}' is shown"


def _list(xs: list[UiLink]) -> str:
    return ", ".join(f"{x.role} {x.item}".strip() for x in xs[:8]) + (f" and {len(xs) - 8} more" if len(xs) > 8 else "")


def _expected(spec: CheckSpec) -> str:
    t, is_ = spec.target, "is" if spec.expect != Expectation.ABSENT else "is not"
    page = f" of {t['item']}" if t.get("item") else f" of {t['document']}" if t.get("document") else f" of a {t['type']}" if t.get("type") else ""
    if spec.kind == CheckKind.UI_MENU_ENTRY:
        side = t.get("menu", "any")
        return f"'{t.get('entry')}' {is_} offered in the '+' menu {'beside' if side == 'any' else side} the title{page}"
    if spec.kind == CheckKind.UI_LINK_SHOWN:
        what = " ".join(x for x in (f"'{t['link_role']}'" if t.get("link_role") else "", f"to {t['linked_item']}" if t.get("linked_item") else "") if x)
        return f"link {what} {is_} shown " + ("in the Linked Work Items table" if t.get("side") == "table" else f"{t.get('side')} the title") + page
    return f"'{t.get('field')}' {is_} shown on the page{page}" + (f" with the value '{t['value']}'" if t.get("value") else "")


# ---------------------------------------------------------------- results about the pages themselves
def page_results(ui: UiInspection) -> list[CheckResult]:
    def add(cid: str, name: str, status: TestStatus, expected: str, actual: str, evidence: list[str], severity: Severity = Severity.ERROR) -> None:
        out.append(CheckResult(check_id=cid, group=GROUP, name=name, status=status, severity=severity, expected=expected, actual=actual,
                               evidence=evidence, mechanism=MECHANISM))
    out: list[CheckResult] = []
    for p in ui.pages:
        ref, shot = p.target.label, [f"screenshot {s.file}: {s.caption}" for s in p.shots[:1]]
        ok = p.state == UiPageState.OK
        add(f"U01:{p.target.ref}", f"{ref} opens in the browser", P if ok else F if p.state == UiPageState.NOT_FOUND else B, "the page opens for the signed-in user",
            "opened" if ok else p.problem, [f"address: {p.url}", f"signed in as {ui.user or 'an unknown user'}", *shot])
        if not ok:
            continue
        if p.target.kind == UiTargetKind.WORK_ITEM and p.has_link_table:
            head, table = {x.item for x in p.links if x.side != "table"}, {x.item for x in p.links if x.side == "table"}
            same = head == table
            add(f"U02:{p.target.ref}", f"{ref}: the links beside the title and in the table are the same", P if same else PP,
                "the same linked Work Items in both places", "the same" if same else "different",
                [f"{len(head)} beside the title, {len(table)} in the table"] + ([f"only beside the title: {', '.join(sorted(head - table))}"] if head - table else [])
                + ([f"only in the table: {', '.join(sorted(table - head))}"] if table - head else []), Severity.WARNING)
        shown = [m for m in p.menus if m.shown]
        if shown:
            good = all(m.opened and m.closed for m in shown)
            add(f"U03:{p.target.ref}", f"{ref}: the '+' menus open and close", P if good else F, "every '+' opens a menu that closes again",
                f"{sum(m.opened for m in shown)} of {len(shown)} opened, {sum(m.closed for m in shown)} closed", [_menu_text(m) for m in p.menus], Severity.WARNING)
        trouble = p.messages + [f"JavaScript: {e}" for e in p.js_errors]
        add(f"U04:{p.target.ref}", f"{ref}: no warnings or errors on the page", PP if trouble else P, "no warning or error is shown to the user, no JavaScript error",
            f"{len(trouble)} found" if trouble else "none", trouble[:15], Severity.WARNING)
    changed = [p.target.label for p in ui.pages if p.edit_mode]
    if ui.stopped_requests or changed:
        add("U05", "Nothing was changed by the inspection", PP if not changed else F, "no request that could change something, no page in edit mode",
            f"{len(ui.stopped_requests)} request(s) were stopped before they were sent" + (f"; in edit mode: {', '.join(changed)}" if changed else ""),
            [f"stopped: {x}" for x in ui.stopped_requests[:15]], Severity.WARNING)
    return out


def _menu_text(m: UiMenu) -> str:
    return f"{m.side} the title: " + (", ".join(m.entries) if m.entries else m.problem or "empty")

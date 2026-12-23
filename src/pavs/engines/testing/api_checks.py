"""Tests of the REST API that only read: is a sign-in demanded, are errors answered properly, may a role read, which actions does the server offer.

Nothing here creates or changes anything. Every identity gets a connection of its own, so a cookie of one account can never answer for
another. What cannot be asked is a note with the reason, not a result.
"""
from __future__ import annotations

from dataclasses import dataclass

from ...domain.config import SectionStatus
from ...domain.enums import ProviderKind, TestStatus
from ...domain.errors import PavsError
from ...domain.requirements import CheckKind, Expectation, Requirement, TestCase
from ...domain.testing import CheckResult, Severity
from ...polarion.rest.client import RestClient
from ..inspection.base import Collector, InspectionContext
from ..inspection.enums import as_list, read_enum
from .behaviour import Account, classify
from .calls import watch
from .view import ConfigView, norm

GROUP = "API"
MECHANISM = "REST API (reading only)"
MAX_ACCOUNTS, MAX_CASES = 10, 60
NO_ITEM = "PAVS-NO-SUCH-ITEM"
READ = "WorkItem.read"


@dataclass
class ApiTester:
    session: object                     # polarion.connection.Session
    project: str
    view: ConfigView | None
    accounts: dict[str, Account]
    report: object = staticmethod(lambda m, p: None)

    def __post_init__(self) -> None:
        self.results: list[CheckResult] = []
        self.notes: list[str] = []
        self._item: str | None = None

    def run(self, cases: list[TestCase], requirements: dict[str, Requirement]) -> tuple[list[CheckResult], list[str]]:
        s = self.session
        if s is None or s.rest is None:
            why = next((p.detail for p in s.profile.providers if p.kind == ProviderKind.REST), "") if s is not None else "there is no connection"
            self._add("A00", "REST API", TestStatus.BLOCKED, "tests of the REST API", "not run: there is no sign-in to the REST API", [why or "Connect with a Personal Access Token."])
            return self.results, self.notes
        self.report("Testing the REST API", 5)
        self._sign_in_needed()
        self._unknown_item()
        for i, a in enumerate(self.accounts.values()):
            if i == MAX_ACCOUNTS:
                self.notes.append(f"{len(self.accounts) - MAX_ACCOUNTS} more test account(s) were not checked.")
                break
            self._who_is(a)
        mine = [c for c in cases if (c.check.kind == CheckKind.PERMISSION and str(c.check.target.get("permission", "")).endswith(READ)) or c.check.kind == CheckKind.TRANSITION]
        for i, c in enumerate(mine[:MAX_CASES]):
            self.report(f"Asking the REST API: {c.title}", 20 + int(75 * i / len(mine)))
            (self._may_read if c.check.kind == CheckKind.PERMISSION else self._offered)(c, requirements.get(c.requirement_id))
        if len(mine) > MAX_CASES:
            self.notes.append(f"{len(mine) - MAX_CASES} more check(s) were not asked through the API: at most {MAX_CASES} per run.")
        return self.results, self.notes

    # ------------------------------------------------------------------ helpers
    def _add(self, check_id: str, name: str, status: TestStatus, expected: str, actual: str, evidence: list[str], w=None, case: TestCase | None = None, req: Requirement | None = None) -> None:
        r = CheckResult(check_id=check_id, group=GROUP, name=name, status=status, severity=Severity.ERROR if status == TestStatus.FAIL else Severity.INFO, expected=expected, actual=actual,
                        evidence=evidence, mechanism=MECHANISM, requirement_id=req.id if req else "", requirement_label=req.label if req else "", criterion=case.criterion if case else "")
        self.results.append(w.stamp(r) if w is not None else r)

    def _get(self, path: str, token: str | None, params=None):
        """A request with a connection of its own: no cookies, no other identity."""
        with self.session.transport.fresh() as t:
            return RestClient(t, self.session.environment.base_url, token).send("GET", path, params=params)

    def _error_answer(self, check_id: str, name: str, expected: str, exc: Exception, w) -> None:
        self._add(check_id, name, TestStatus.BLOCKED, expected, "no usable answer", [str(exc)], w)

    # ------------------------------------------------------------------ the API itself
    def _sign_in_needed(self) -> None:
        name, want = "The REST API demands a sign-in", "a request without a sign-in is refused"
        with watch(self.session, []) as w:
            try:
                r = self._get(f"/projects/{self.project}", None)
            except PavsError as exc:
                return self._error_answer("A01", name, want, exc, w)
        said = f"Without a sign-in the server answered HTTP {r.status_code}"
        if r.status_code in (401, 403):
            self._add("A01", name, TestStatus.PASS, want, f"refused with HTTP {r.status_code}", [said], w)
        elif 200 <= r.status_code < 300 and "json" in r.headers.get("content-type", ""):
            self._add("A01", name, TestStatus.FAIL, want, "the project was shown to somebody who is not signed in", [said], w)
        else:                                           # for example a redirect to a sign-in page, or a proxy
            self._add("A01", name, TestStatus.PARTIAL_PASS, want, f"nothing was shown, but the answer is HTTP {r.status_code} and not a refusal", [said], w)

    def _unknown_item(self) -> None:
        name, want = "Asking for something that does not exist gives a proper error", "an error answer (HTTP 4xx) in the format of the API"
        with watch(self.session, []) as w:
            try:
                r = self.session.rest.send("GET", f"/projects/{self.project}/workitems/{NO_ITEM}")
            except PavsError as exc:
                return self._error_answer("A02", name, want, exc, w)
        try:
            proper = bool(r.json().get("errors"))
        except Exception:
            proper = False
        said = [f"GET Work Item {NO_ITEM}: HTTP {r.status_code}, {'with' if proper else 'without'} a list of errors"]
        if r.status_code in (401, 403):
            self._add("A02", name, TestStatus.BLOCKED, want, f"the signed-in account may not ask (HTTP {r.status_code})", said, w)
        elif 400 <= r.status_code < 500:
            self._add("A02", name, TestStatus.PASS if proper else TestStatus.PARTIAL_PASS, want, f"HTTP {r.status_code}" + ("" if proper else ", but not in the format of the API"), said, w)
        else:
            self._add("A02", name, TestStatus.FAIL, want, f"HTTP {r.status_code}", said, w)

    def _who_is(self, a: Account) -> None:
        """A permission test is worth nothing when the token belongs to somebody else."""
        name, want = f"The token of the test account '{a.user}' belongs to it", f"the server knows the token as '{a.user}'"
        with watch(self.session, []) as w:
            try:
                r = self._get("/user", a.token, {"fields[users]": "id"})
            except PavsError as exc:
                return self._error_answer(f"A03:{a.user}", name, want, exc, w)
        kind, detail = classify(r)
        if kind != "granted":
            self._add(f"A03:{a.user}", name, TestStatus.BLOCKED, want, "the token was rejected" if kind == "auth" else f"the server did not say (HTTP {r.status_code})", [detail or "no detail"], w)
            return
        try:
            data = r.json().get("data") or {}
            who = str((data.get("attributes") or {}).get("id") or data.get("id") or "")
        except Exception:
            who = ""
        ok = who.lower() == a.user.lower()
        self._add(f"A03:{a.user}", name, TestStatus.PASS if ok else TestStatus.FAIL if who else TestStatus.BLOCKED, want, f"the token belongs to '{who}'" if who else "the answer names no user", [f"Role '{a.role}'"], w)

    # ------------------------------------------------------------------ what the requirements demand
    def _some_item(self) -> str:
        """An existing Work Item that the signed-in account can really open; '' when there is none."""
        if self._item is None:
            self._item = ""
            for it in self.session.rest.iterate(f"/projects/{self.project}/workitems", {"fields[workitems]": "id"}, page_size=1, max_items=1):
                ref = str(it.get("id", "")).split("/")[-1]
                if ref and classify(self.session.rest.send("GET", f"/projects/{self.project}/workitems/{ref}"))[0] == "granted":
                    self._item = ref
        return self._item

    def _may_read(self, c: TestCase, req: Requirement | None) -> None:
        role = (self.view.resolve_role(c.check.target["role"]) if self.view else None) or c.check.target["role"]
        a = self.accounts.get(role)
        if a is None:
            self.notes.append(f"{c.title}: there is no test account for the role '{role}', so reading was not tried.")
            return
        want = c.check.expect == Expectation.GRANTED
        expected, name = f"'{a.user}' ({role}) {'may' if want else 'may not'} read a Work Item", f"Really tried: {c.title}"
        with watch(self.session, []) as w:
            try:
                ref = self._some_item()
                if not ref:
                    self.notes.append(f"{c.title}: the project has no Work Item that could be opened, so reading was not tried.")
                    return
                r = self._get(f"/projects/{self.project}/workitems/{ref}", a.token)
            except PavsError as exc:
                return self._error_answer(f"A04:{c.id}", name, expected, exc, w)
        kind, detail = classify(r)
        ev = [f"The signed-in account can open Work Item {ref}, so a refusal is about '{a.user}'.", f"Answer for '{a.user}': HTTP {r.status_code}" + (f", {detail}" if detail else "")]
        if kind in ("granted", "denied"):
            got = kind == "granted"
            self._add(f"A04:{c.id}", name, TestStatus.PASS if got == want else TestStatus.FAIL, expected, f"really {'allowed' if got else 'refused'} for '{a.user}'", ev, w, c, req)
        else:
            self._add(f"A04:{c.id}", name, TestStatus.BLOCKED, expected, {"auth": "the token of the test account was rejected", "endpoint": "the account may not use this part of the REST API at all"}.get(kind, "an answer that does not say it"), ev, w, c, req)

    def _offered(self, c: TestCase, req: Requirement | None) -> None:
        """Which actions the server offers for an existing Work Item in the first status. Asking changes nothing."""
        t, v = c.check.target, self.view
        wi = v.resolve_type(t["type"]) if v else None
        a, b = (v.resolve_status(t["from_status"], wi), v.resolve_status(t["to_status"], wi)) if wi else (None, None)
        if not (a and b):
            self.notes.append(f"{c.title}: the type or a status is not known in the project, so the server was not asked.")
            return
        want = c.check.expect == Expectation.ALLOWED
        expected, name = f"the server {'offers' if want else 'offers no'} action from '{a}' to '{b}'", f"Asked the server: {c.title}"
        with watch(self.session, []) as w:
            try:
                found = next((i for i in self.session.rest.iterate(f"/projects/{self.project}/workitems", {"query": f"type:{wi} AND status:{a}", "fields[workitems]": "id,status,type"}, page_size=20, max_items=20)
                              if (i.get("attributes") or {}).get("status") == a and (i.get("attributes") or {}).get("type", wi) == wi), None)
                if found is None:
                    self.notes.append(f"{c.title}: the project has no '{wi}' in status '{a}', so the server could not be asked.")
                    return
                ref = str(found["id"]).split("/")[-1]
                acts = self.session.rest.get(f"/projects/{self.project}/workitems/{ref}/actions/getWorkflowActions").get("data") or []
            except PavsError as exc:
                return self._error_answer(f"A05:{c.id}", name, expected, exc, w)
        there = [x for x in acts if x.get("targetStatus") == b]
        free = [x for x in there if x.get("available")]
        ev = [f"Asked for the existing Work Item {ref} ({wi}, status '{a}') as the signed-in account. Nothing was changed.",
              *(f"Action '{x.get('name') or x.get('nativeActionId')}' leads to '{b}': {'available' if x.get('available') else 'not available, ' + (x.get('unavailableReason') or 'no reason given')}" for x in there[:5])]
        if want and there and not free:
            status, actual = TestStatus.BLOCKED, "the action exists, but not for this Work Item and account right now"
        else:
            status, actual = TestStatus.PASS if bool(free) == want else TestStatus.FAIL, f"{'an action is offered' if free else 'no action is offered'}"
        self._add(f"A05:{c.id}", name, status, expected, actual, ev, w, c, req)


# ---------------------------------------------------------------- the same question, asked a second time
SECOND = (CheckKind.TYPE_EXISTS, CheckKind.LINK_ROLE_EXISTS, CheckKind.FIELD_EXISTS, CheckKind.FIELD_REQUIRED, CheckKind.ENUM_CONTAINS)
_AREA = {CheckKind.TYPE_EXISTS: "types", CheckKind.LINK_ROLE_EXISTS: "links", CheckKind.FIELD_EXISTS: "fields", CheckKind.FIELD_REQUIRED: "fields", CheckKind.ENUM_CONTAINS: "enumerations"}


def read_again(session, project: str, view: ConfigView, c: TestCase) -> tuple[bool | None, str]:
    """(is it as expected according to an interface the first reading did not use, in words). None: no independent answer."""
    if session is None or (session.rest is None and session.soap is None):
        return None, "there is no sign-in to an API"
    t, kind = c.check.target, c.check.kind
    sec, wi = view.section(_AREA[kind]), view.resolve_type(t.get("type"))
    if sec is None or sec.status not in (SectionStatus.COMPLETE, SectionStatus.PARTIAL):
        return None, "the first reading is not complete"
    ctx, col = InspectionContext(session=session, project_id=project), Collector("second", "Second reading")
    fresh = tuple(p for p, there in ((ProviderKind.REST, session.rest), (ProviderKind.SOAP, session.soap)) if there is not None and p not in sec.providers)
    if not fresh:
        return None, "the first reading already used every API of this connection, so asking again proves nothing"
    if kind in (CheckKind.FIELD_EXISTS, CheckKind.FIELD_REQUIRED):
        known = view.resolve_field(t["field"], wi)
        if known is not None and not known["custom"]:
            return None, "it is a built-in field, which no API lists"
        fields = _fields(ctx, col, project, wi, fresh) if wi else None
        if fields is None:
            return None, "; ".join(col.result.errors) or ("the API of this server does not list custom fields" if wi else "no single Work Item type is named")
        through, listed = fields
        f = next((x for x in listed if norm(t["field"]) in (norm(x.get("id")), norm(x.get("name")))), None)
        if kind == CheckKind.FIELD_EXISTS:
            return (f is None) == (c.check.expect == Expectation.ABSENT), f"{through}: custom field '{t['field']}' of '{wi}' {'exists' if f else 'does not exist'}"
        if f is None:
            return None, f"{through}: custom field '{t['field']}' of '{wi}' does not exist"
        must = str(f.get("required")).lower() == "true"
        return must == (c.check.expect == Expectation.REQUIRED), f"{through}: custom field '{f['id']}' of '{wi}' is {'required' if must else 'optional'}"
    if kind == CheckKind.ENUM_CONTAINS:
        enum, wanted = view.resolve_enum(t["enum"], wi)[0], [str(x) for x in t.get("options") or []]
    else:
        enum, wanted = ("workitem-type", [t["type"]]) if kind == CheckKind.TYPE_EXISTS else ("workitem-link-role", [t["link_role"]])
    got = read_enum(ctx, col, enum, prefer=fresh) if enum else None
    if got is None:
        return None, "; ".join(col.result.errors) or "the API of this server does not give this list"
    names = {n for o in got[0] for n in (norm(o.id), norm(o.name))}
    there = [x for x in wanted if norm(x) in names]
    ok = not there if c.check.expect == Expectation.ABSENT else len(there) == len(wanted)
    return ok, f"{col.result.providers[0].value.upper()}: '{enum}' has {', '.join(there) or 'none'} of {', '.join(wanted)}"


def _fields(ctx: InspectionContext, col: Collector, project: str, wi: str, through: tuple[ProviderKind, ...]) -> tuple[str, list[dict]] | None:
    if ProviderKind.REST in through and ctx.rest_has("GET /projects/{projectId}/customfields/{resourceType}/{targetType}"):
        path = f"/projects/{project}/customfields/workitems/{wi}"
        body = col.attempt(f"REST {path}", lambda: ctx.rest.get(path))
        if body is not None:
            return "REST", ((body.get("data") or {}).get("attributes") or {}).get("fields") or []
    if ProviderKind.SOAP in through:
        resp = col.attempt(f"SOAP getDefinedCustomFieldTypes({wi})", lambda: ctx.soap.call("Tracker", "getDefinedCustomFieldTypes", {"projectID": project, "typeID": wi}))
        if resp is not None:
            return "SOAP", [f for f in as_list(resp) if isinstance(f, dict)]
    return None

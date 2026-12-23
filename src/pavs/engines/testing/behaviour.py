"""Behavioural tests: really try things in Polarion, but ONLY in an authorized test project.

Safety rules (each is enforced in code and covered by tests):
- every write passes the Write Guard (authorized project + run id, never production without typed confirmation);
- every Work Item created is recorded in the artifact table at once, titled "[PAVS-<run>] ...";
- before deleting anything the item is read back and deleted only if its title still carries our tag;
- a refusal counts only when the server really refused: a missing REST permission, a rejected token or a server error is "blocked";
- at most `max_items` items are created per run; cleanup runs even when a check crashes.
Behavioural tests use the REST API. Without REST (e.g. a server where it is off) they are BLOCKED, never faked.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ...domain.enums import TestStatus
from ...domain.errors import PavsError, TransportError, WriteNotAuthorized
from ...domain.testing import CheckResult, TestArtifact
from ...domain.workflow import LinkNeed
from ...infra.storage import ArtifactRepository
from ...polarion.rest.client import RestClient
from ...polarion.safety import WriteAuthorization
from .view import ConfigView

ENDPOINT_DENIED = "necessary permissions to perform this operation"     # REST endpoint permission, not item permission
MAX_ITEMS = 30                                                         # per run
REFUSALS = (400, 403, 409, 422)


@dataclass
class Account:
    role: str
    user: str
    token: str


@dataclass
class BResult:
    status: TestStatus
    actual: str
    evidence: list[str] = field(default_factory=list)
    mechanism: str = "REST (behavioural test)"


def classify(resp) -> tuple[str, str]:
    """('granted'|'denied'|'endpoint'|'auth'|'other', detail) for a REST response."""
    detail = ""
    try:
        err = (resp.json().get("errors") or [{}])[0]
        detail = err.get("detail", "") or err.get("title", "")
    except Exception:
        detail = resp.reason_phrase
    if 200 <= resp.status_code < 300:
        return "granted", ""
    if resp.status_code == 401:
        return "auth", detail
    if resp.status_code == 403:
        return ("endpoint" if ENDPOINT_DENIED in detail else "denied"), detail
    return "other", f"HTTP {resp.status_code}: {detail}"


class Behaviour:
    def __init__(self, *, session, project: str, run_id: str, env_id: str, auth: WriteAuthorization, view: ConfigView,
                 accounts: dict[str, Account], artifacts: ArtifactRepository, max_items: int = MAX_ITEMS) -> None:
        self.s = session
        self.project = project
        self.run_id = run_id
        self.env_id = env_id
        self.auth = auth
        self.view = view
        self.accounts = accounts
        self.artifacts = artifacts
        self.max_items = max_items
        self.prefix = f"[PAVS-{run_id}]"
        self.created: list[TestArtifact] = []
        self.unsure: list[str] = []                 # creations without an answer: an item may exist that has no record
        self.foreign: dict[str, str] = {}           # Work Items the workflow itself linked to ours -> how they were noticed
        self.attempts: list[CheckResult] = []       # every try as it went, before it is merged into the result of a check
        self.decided: dict[str, BResult] = {}       # check id -> what the workflow scenarios found (engines.testing.scenarios)
        self.admin: RestClient | None = session.rest
        self._clients: dict[str, RestClient] = {}

    # ------------------------------------------------------------------ availability
    def available(self) -> tuple[bool, str]:
        if self.admin is None:
            return False, ("Behavioural tests use the REST API, which is not signed in for this environment "
                           "(needs a Personal Access Token and REST enabled on the server).")
        return True, ""

    def client_for(self, account: Account) -> RestClient:
        if account.user not in self._clients:
            self._clients[account.user] = RestClient(self.s.transport, self.s.environment.base_url, account.token)
        return self._clients[account.user]

    # ------------------------------------------------------------------ primitive REST calls (all writes carry the authorization)
    def _send(self, client: RestClient, method: str, path: str, body=None, params=None):
        return client.send(method, path, json=body, params=params, write_auth=self.auth)

    def _path(self, ref: str = "") -> str:
        return f"/projects/{self.project}/workitems" + (f"/{ref}" if ref else "")

    def create_item(self, client: RestClient, wi_type: str, tail: str, extra: dict | None = None) -> tuple[str | None, str]:
        if len(self.created) >= self.max_items:
            return None, f"limit of {self.max_items} test Work Items per run reached"
        title = f"{self.prefix} {tail}"
        body = {"data": [{"type": "workitems", "attributes": {"type": wi_type, "title": title, **(extra or {})}}]}
        art = TestArtifact(run_id=self.run_id, environment_id=self.env_id, project_id=self.project, ref="", title=title)
        self.artifacts.add(art)                  # recorded before it is sent: a crash can never leave an item nobody knows about
        try:
            resp = self._send(client, "POST", self._path(), body)
        except TransportError:
            self.unsure.append(title)
            raise
        except PavsError:
            self.artifacts.forget(art.id)        # refused by this program, so it was not sent
            raise
        kind, detail = classify(resp)
        if kind != "granted":
            if resp.status_code < 500:           # after a server error nobody knows, so the record stays
                self.artifacts.forget(art.id)
            return None, f"{kind}: {detail}" if detail else kind
        try:
            ref = resp.json()["data"][0]["id"].split("/")[-1]
        except Exception:
            self.unsure.append(title)
            return None, "the server created something but returned no id"
        art.ref = ref
        self.artifacts.set_ref(art.id, ref)
        self.created.append(art)
        return ref, ""

    def get_item(self, client: RestClient, ref: str):
        return self._send(client, "GET", self._path(ref), params={"fields[workitems]": "title,status,type"})

    # ------------------------------------------------------------------ choosing a type to test with
    def test_type(self) -> str | None:
        types = [t["id"] for t in self.view.types()]
        for t in ("task", "issue", "defect"):
            if t in types:
                return t
        return types[0] if types else None

    # ------------------------------------------------------------------ workflow transition (allowed)
    def transition(self, wi_type: str, from_status: str, to_status: str, action_id: str,
                   required_fields: list[str], user_id: str | None, prefill: list[str] | None = None,
                   links: list[LinkNeed] | None = None, conditions: list[str] | None = None) -> BResult:
        """`conditions`: what the action also demands and this program cannot prepare. A refusal is then no proof of an error."""
        ok, why = self.available()
        if not ok:
            return BResult(TestStatus.BLOCKED, "not run", [why])
        ref, ev, problem = self.prepare(wi_type, from_status, f"{wi_type} {from_status}->{to_status}", prefill or [], links or [], user_id)
        if problem is not None:
            return problem
        excuse = [f"The action also demands something this program does not prepare: {'; '.join(conditions)}. Prepare it by hand and test again."] if conditions else []
        acts = self._send(self.admin, "GET", self._path(ref) + "/actions/getWorkflowActions")
        if acts.status_code != 200:
            return BResult(TestStatus.BLOCKED, "could not read the available workflow actions", ev + [classify(acts)[1]])
        listing = acts.json().get("data") or []
        mine = next((a for a in listing if a.get("nativeActionId") == action_id or a.get("id") == action_id), None)
        if mine is None:
            return BResult(TestStatus.FAIL, f"action '{action_id}' is not offered for a '{wi_type}' in '{from_status}'",
                           ev + ["Actions offered: " + ", ".join(a.get("nativeActionId", "?") for a in listing)])
        if not mine.get("available", True):
            if excuse:
                return BResult(TestStatus.BLOCKED, f"action '{action_id}' is not available: {mine.get('unavailableReason') or 'no reason given'}", ev + excuse)
            return BResult(TestStatus.FAIL, f"action '{action_id}' is not available: {mine.get('unavailableReason', 'no reason given')}",
                           ev + ["The configuration lists this transition, but the server refuses it for a fresh item. "
                                 "A condition or a missing required field is in the way."])
        attrs, rels, missing = self._fill_required(required_fields, wi_type, user_id)
        if missing:
            return BResult(TestStatus.BLOCKED, "the action needs fields this tool cannot fill automatically",
                           ev + [f"Fill by hand and retest: {', '.join(missing)}"])
        before = self._everything(ref)
        kind, detail = classify(self._run_action(ref, action_id, attrs, rels))
        if kind != "granted" and excuse and kind in ("other", "denied"):
            return BResult(TestStatus.BLOCKED, f"the server rejected action '{action_id}'", ev + [detail or kind] + excuse)
        if kind != "granted":
            return BResult(TestStatus.FAIL if kind in ("other", "denied") else TestStatus.BLOCKED,
                           f"the server rejected action '{action_id}'", ev + [detail or kind])
        after = self.get_item(self.admin, ref)
        status = ((after.json().get("data") or {}).get("attributes") or {}).get("status") if after.status_code == 200 else None
        ev.append(f"Ran action '{action_id}'; the Work Item is now in status '{status}'")
        ev += self._effects(ref, action_id, before, set(attrs) | set(rels))
        if status == to_status:
            return BResult(TestStatus.PASS, f"{from_status} -> {to_status} worked on a real Work Item ({ref})", ev)
        return BResult(TestStatus.FAIL, f"the status after the action is '{status}', expected '{to_status}'", ev)

    # ------------------------------------------------------------------ what must be refused
    def prepare(self, wi_type: str, status: str, tail: str, prefill: list[str], links: list[LinkNeed], user_id: str | None) -> tuple[str, list[str], BResult | None]:
        """A new Work Item in `status`, with filled fields and linked items. The last value says why it could not be prepared."""
        no = lambda what, ev: ("", ev, BResult(TestStatus.BLOCKED, what, ev))  # noqa: E731
        ref, err = self.create_item(self.admin, wi_type, tail, {"status": status})
        if ref is None:
            return no("could not create a test Work Item", [f"Creating a '{wi_type}' in status '{status}' failed: {err}",
                                                            "The test needs a Work Item in the starting status; fix the cause or test this by hand."])
        now = self._status(ref)
        if now != status:
            return no("the test Work Item is not in the starting status", [f"{ref} was created with status '{status}', but the server gave it '{now}'. Test this by hand."])
        ev = [f"Created test Work Item {ref} in project {self.project} (status '{status}')"]
        attrs, rels, missing = self._fill_required(prefill, wi_type, user_id)
        if missing:
            return no("a condition needs fields this tool cannot fill automatically", ev + [f"Fill by hand and retest: {', '.join(missing)}"])
        if attrs or rels:
            kind, detail = classify(self._send(self.admin, "PATCH", self._path(ref), self._body(ref, attrs, rels)))
            if kind != "granted":
                return no("could not fill the fields a condition looks at", ev + [f"{', '.join([*attrs, *rels])}: {detail or kind}"])
            ev.append(f"Filled before the action: {', '.join([*attrs, *rels])}")
        for n in links:
            other, err = self.create_item(self.admin, n.other_type, f"linked to {ref}", {"status": n.other_status} if n.other_status else None)
            if other is None:
                return no("could not create the linked test Work Item", ev + [f"Creating {n.describe()} failed: {err}"])
            if n.other_status and self._status(other) != n.other_status:
                return no("the linked test Work Item is not in the needed status", ev + [f"{other} should be in status '{n.other_status}'"])
            a, b = (other, ref) if n.back else (ref, other)
            kind, detail = classify(self._send(self.admin, "POST", self._path(a) + "/linkedworkitems", {"data": [{"type": "linkedworkitems", "attributes": {"role": n.role},
                                               "relationships": {"workItem": {"data": {"type": "workitems", "id": f"{self.project}/{b}"}}}}]}))
            if kind != "granted":
                return no("could not link the test Work Items", ev + [f"{a} --{n.role}--> {b}: {detail or kind}"])
            ev.append(f"Linked {a} --{n.role}--> {b}" + (f" (status '{n.other_status}')" if n.other_status else ""))
        return ref, ev, None

    def refused_transition(self, wi_type: str, from_status: str, to_status: str, actions: list[str], fields: list[str], user_id: str | None) -> BResult:
        """Nothing may lead from one status to the other. The server is asked, and every action that leads there from elsewhere is tried."""
        ok, why = self.available()
        if not ok:
            return BResult(TestStatus.BLOCKED, "not run", [why])
        ref, ev, problem = self.prepare(wi_type, from_status, f"{wi_type} {from_status}->{to_status} must be refused", [], [], user_id)
        if problem is not None:
            return problem
        acts = self._send(self.admin, "GET", self._path(ref) + "/actions/getWorkflowActions")
        if acts.status_code != 200:
            return BResult(TestStatus.BLOCKED, "could not read the available workflow actions", ev + [classify(acts)[1]])
        listing = acts.json().get("data") or []
        name = lambda a: a.get("nativeActionId") or a.get("id", "?")  # noqa: E731
        offered = [name(a) for a in listing if a.get("available", True) and a.get("targetStatus") == to_status]
        ev.append(f"Actions the server offers in '{from_status}': " + (", ".join(f"{name(a)} -> {a.get('targetStatus')}" for a in listing if a.get("available", True)) or "none"))
        tried = list(dict.fromkeys(offered + actions))
        for action in tried:
            wanted = [f for a in listing if name(a) == action for f in a.get("requiredFields") or []]
            attrs, rels, _missing = self._fill_required(list(dict.fromkeys([*wanted, *fields])), wi_type, user_id)
            what, detail = self._must_refuse(ref, action, attrs, rels, from_status)
            ev.append(f"Tried '{action}': {what}" + (f" ({detail})" if detail else ""))
            if what == "unclear":
                return BResult(TestStatus.BLOCKED, f"the server gave no usable answer for '{action}'", ev)
            if what != "refused":
                now = self._status(ref)
                if now == to_status:
                    return BResult(TestStatus.FAIL, f"{from_status} -> {to_status} is possible with the action '{action}'", ev)
                return BResult(TestStatus.ERROR, f"'{action}' was accepted and the status is now '{now}'", ev + ["The workflow that was read lists no such transition. Read the configuration again."])
        ev.append("Only workflow actions were tried. Writing the status field directly through an API is not covered.")
        if offered:
            return BResult(TestStatus.PARTIAL_PASS, f"refused, although the server offers {', '.join(offered)}", ev)
        return BResult(TestStatus.PASS, f"{from_status} -> {to_status} was really refused ({ref} is still in '{from_status}')" if tried else
                       f"no action leads from '{from_status}' to '{to_status}' ({ref})", ev)

    def refused_action(self, wi_type: str, from_status: str, action: str, required_fields: list[str], prefill: list[str], links: list[LinkNeed], user_id: str | None,
                       missing_field: str = "") -> tuple[BResult, str]:
        """An action whose demands are not all met. Also returns the server's words: whether they name the reason is judged by the caller."""
        ok, why = self.available()
        if not ok:
            return BResult(TestStatus.BLOCKED, "not run", [why]), ""
        ref, ev, problem = self.prepare(wi_type, from_status, f"{wi_type} {action} must be refused", prefill, links, user_id)
        if problem is not None:
            return problem, ""
        if missing_field:
            have = self._everything(ref)
            if have is None:
                return BResult(TestStatus.BLOCKED, "the test Work Item could not be read back", ev), ""
            if have.get(missing_field) not in (None, "", [], False):
                return BResult(TestStatus.BLOCKED, f"'{missing_field}' is filled as soon as the Work Item is created", ev + [f"{ref} has {missing_field} = {_short(have[missing_field])}, so leaving it out cannot be tried."]), ""
        attrs, rels, missing = self._fill_required(required_fields, wi_type, user_id)
        if missing:
            ev.append(f"Also empty, because this tool cannot fill it: {', '.join(missing)}")
        what, detail = self._must_refuse(ref, action, attrs, rels, from_status)
        ev.append(f"Tried '{action}': {what}" + (f" ({detail})" if detail else ""))
        if what == "refused":
            return BResult(TestStatus.PASS, f"really refused: {detail or 'no reason given'} ({ref} is still in '{from_status}')", ev), detail
        if what == "unclear":
            return BResult(TestStatus.BLOCKED, "the server gave no usable answer", ev), detail
        return BResult(TestStatus.FAIL, f"the server accepted it: the status is now '{self._status(ref)}'", ev), detail

    def _must_refuse(self, ref: str, action: str, attrs: dict, rels: dict, status: str) -> tuple[str, str]:
        """('refused' | 'accepted' | 'unclear', the server's words). Refused also means: the status did not change."""
        resp = self._run_action(ref, action, attrs, rels)
        kind, detail = classify(resp)
        now = self._status(ref)
        if kind == "granted" or (now is not None and now != status):
            return "accepted", detail
        if kind in ("endpoint", "auth") or resp.status_code not in REFUSALS or now is None:
            return "unclear", detail or kind
        return "refused", detail

    # ------------------------------------------------------------------ reading back
    def _body(self, ref: str, attrs: dict, rels: dict) -> dict:
        return {"data": {"type": "workitems", "id": f"{self.project}/{ref}", "attributes": attrs, "relationships": rels}}

    def _run_action(self, ref: str, action: str, attrs: dict, rels: dict):
        return self._send(self.admin, "PATCH", self._path(ref), self._body(ref, attrs, rels), params={"workflowAction": action})

    def _status(self, ref: str) -> str | None:
        r = self.get_item(self.admin, ref)
        return ((r.json().get("data") or {}).get("attributes") or {}).get("status") if r.status_code == 200 else None

    def _everything(self, ref: str) -> dict | None:
        """All fields of a test Work Item, links and user fields included; None if it could not be read."""
        r = self._send(self.admin, "GET", self._path(ref), params={"fields[workitems]": "@all"})
        if r.status_code != 200:
            return None
        d = r.json().get("data") or {}
        return {**(d.get("attributes") or {}), **{k: (v or {}).get("data") for k, v in (d.get("relationships") or {}).items()}}

    def _effects(self, ref: str, action: str, before: dict | None, sent: set[str]) -> list[str]:
        """What the action changed besides the status: the visible effect of workflow functions and scripts."""
        after = self._everything(ref)
        if before is None or after is None:
            return ["What the action changed besides the status could not be read."]
        out = [f"{k}: {_short(before.get(k))} -> {_short(v)}" for k, v in after.items() if k not in sent | {"status", "updated"} and v != before.get(k)]
        ours = {a.ref for a in self.created}
        new = {str(x.get("id", "")).split("/")[-1] for x in after.get("linkedWorkItems") or [] if isinstance(x, dict)} - ours - {""}
        for x in new - {str(y.get("id", "")).split("/")[-1] for y in before.get("linkedWorkItems") or [] if isinstance(y, dict)}:
            self.foreign[x] = f"linked to {ref} by the action '{action}'"
        return ["Also changed by the action: " + "; ".join(out)] if out else ["The action changed nothing besides the status and the fields that were sent."]

    def _fill_required(self, fields: list[str], wi_type: str, user_id: str | None) -> tuple[dict, dict, list[str]]:
        attrs: dict = {}
        rels: dict = {}
        missing: list[str] = []
        for f in fields:
            if f == "assignee":
                if user_id:
                    rels["assignee"] = {"data": [{"type": "users", "id": user_id}]}
                else:
                    missing.append("assignee (current user unknown)")
                continue
            info = self.view.resolve_field(f, wi_type)
            options = None
            if info and str(info.get("enum_id") or "").startswith("@user"):     # a user-picker field: use the current user
                if user_id:
                    one = {"type": "users", "id": user_id}
                    rels[f] = {"data": [one] if info.get("multi") else one}
                else:
                    missing.append(f"{f} (current user unknown)")
                continue
            if info and info.get("enum_id") and not str(info["enum_id"]).startswith("@"):
                options = self.view.enum_options(info["enum_id"], wi_type)
            elif f in ("resolution", "severity", "priority"):
                options = self.view.enum_options(f, wi_type)
            if options:
                pick = next((o for o in options if o.get("default")), options[0])
                attrs[f] = pick["id"]
            elif info and info.get("custom") and not info.get("enum_id"):
                t = (info.get("type") or "string").lower()
                attrs[f] = (1 if "int" in t else True if "bool" in t else 1.0 if "float" in t else "PAVS test")
            else:
                missing.append(f)
        return attrs, rels, missing

    # ------------------------------------------------------------------ permission, as a real test account
    SUPPORTED = {("WorkItem", "read"), ("WorkItem", "modify"), ("WorkItem", "delete"), ("WorkItem", "create"),
                 ("Comment", "create")}

    def permission_as(self, account: Account, obj: str, action: str, expect_granted: bool) -> BResult | None:
        if (obj, action) not in self.SUPPORTED:
            return None
        ok, why = self.available()
        if not ok:
            return BResult(TestStatus.BLOCKED, "not run", [why])
        wi_type = self.test_type()
        if wi_type is None:
            return BResult(TestStatus.BLOCKED, "no Work Item type is known", ["Inspect the project first."])
        client = self.client_for(account)
        ev: list[str] = []

        if (obj, action) == ("WorkItem", "create"):
            ref, err = self.create_item(client, wi_type, f"created by {account.user}")
            return self._judge(expect_granted, "granted" if ref else err.split(":")[0] if err else "other",
                               err, account, ev + ([f"Work Item {ref} was created by '{account.user}'"] if ref else []))

        ref, err = self.create_item(self.admin, wi_type, f"{action} test for {account.user}")
        if ref is None:
            return BResult(TestStatus.BLOCKED, "could not create the test Work Item", [f"Creating a '{wi_type}' failed: {err}"])
        ev.append(f"Test Work Item {ref} created by the admin account; the check runs as '{account.user}' ({account.role})")
        control = classify(self.get_item(client, ref))
        if control[0] in ("endpoint", "auth"):
            reason = ("the token was rejected" if control[0] == "auth" else
                      "the account has no REST permission for GET (REST endpoint permissions in Administration)")
            return BResult(TestStatus.BLOCKED, f"'{account.user}' cannot use the REST API", ev + [reason])
        if control[0] == "denied" and action != "read":
            ev.append("Note: the account cannot read the item either, so a denial may come from missing read access.")

        if (obj, action) == ("WorkItem", "read"):
            kind, detail = control
        elif (obj, action) == ("WorkItem", "modify"):
            kind, detail = classify(self._send(client, "PATCH", self._path(ref), {"data": {
                "type": "workitems", "id": f"{self.project}/{ref}", "attributes": {"title": f"{self.prefix} edited by {account.user}"}}}))
        elif (obj, action) == ("WorkItem", "delete"):
            resp = self._send(client, "DELETE", self._path(), {"data": [{"type": "workitems", "id": f"{self.project}/{ref}"}]})
            kind, detail = classify(resp)
            if kind == "granted":
                self._forget(ref)
        else:   # Comment.create
            kind, detail = classify(self._send(client, "POST", self._path(ref) + "/comments", {"data": [{
                "type": "workitem_comments", "attributes": {"text": {"type": "text/plain", "value": f"{self.prefix} test comment"}}}]}))
        return self._judge(expect_granted, kind, detail, account, ev)

    def _judge(self, expect_granted: bool, kind: str, detail: str, account: Account, ev: list[str]) -> BResult:
        if kind == "endpoint":
            return BResult(TestStatus.BLOCKED, f"'{account.user}' lacks the REST endpoint permission for this verb",
                           ev + [detail, "This says nothing about the Work Item permission itself. Grant the REST "
                                         "endpoint permission to the test role (Administration > Roles) and retest."])
        if kind == "auth":
            return BResult(TestStatus.BLOCKED, "the test account's token was rejected", ev + [detail])
        if kind == "other":
            return BResult(TestStatus.ERROR, "unexpected answer from the server", ev + [detail])
        granted = kind == "granted"
        ev.append(f"Server answer for '{account.user}': {'allowed' if granted else 'refused'}" + (f" ({detail})" if detail and not granted else ""))
        if granted == expect_granted:
            return BResult(TestStatus.PASS, f"really {'allowed' if granted else 'refused'} for '{account.user}'", ev)
        return BResult(TestStatus.FAIL, f"really {'allowed' if granted else 'refused'} for '{account.user}', "
                                        f"but the requirement says {'allowed' if expect_granted else 'refused'}", ev)

    def _forget(self, ref: str) -> None:
        for a in self.created:
            if a.ref == ref and a.deleted_at is None:
                self.artifacts.mark_deleted(a.id)
                from ...domain.models import utcnow
                a.deleted_at = utcnow()

    # ------------------------------------------------------------------ cleanup (always runs)
    def cleanup(self) -> tuple[int, list[str], list[str]]:
        """(deleted, leftovers, log). Deletes only items that still carry our tag in their title."""
        return cleanup_artifacts(self.s, self.artifacts, self.auth, self.project, self.env_id,
                                 [a for a in self.created if a.deleted_at is None])


def _short(v) -> str:
    if isinstance(v, dict):
        v = v.get("value") or v.get("id") or v
    if isinstance(v, list):
        v = [x.get("id", x) if isinstance(x, dict) else x for x in v]
    return "(empty)" if v in (None, "", []) else f"'{str(v)[:80]}'"


def _find_by_title(admin: RestClient, project: str, a: TestArtifact) -> str | None:
    """Id of the Work Item with exactly this title, '' if there is none, None if the server could not say."""
    try:
        resp = admin.send("GET", f"/projects/{project}/workitems", params={"query": f'title:"PAVS-{a.run_id}"', "fields[workitems]": "title", "page[size]": "100"})
        if resp.status_code != 200:
            return None
        hits = [w for w in resp.json().get("data") or [] if (w.get("attributes") or {}).get("title") == a.title]
    except (PavsError, ValueError):
        return None
    return hits[0]["id"].split("/")[-1] if hits else ""


def cleanup_artifacts(session, artifacts: ArtifactRepository, auth: WriteAuthorization, project: str, env_id: str,
                      items: list[TestArtifact]) -> tuple[int, list[str], list[str]]:
    admin = session.rest
    log: list[str] = []
    if not items:
        return 0, [], log
    if admin is None:
        return 0, [a.ref for a in items], ["REST is not signed in, so the test Work Items could not be deleted. "
                                           "Reconnect with a Personal Access Token and use 'Clean up test data'."]
    safe: list[TestArtifact] = []
    resolved: set[str] = set()                 # refs that no longer exist in Polarion
    gone = 0                                   # of these, the ones somebody else had deleted or that never existed
    for a in items:
        if not a.ref:                          # it was requested, but the answer was never seen
            found = _find_by_title(admin, project, a)
            if found is None:
                log.append(f"'{a.title}': the project could not be searched for it; left in place")
                continue
            if not found:
                artifacts.mark_deleted(a.id)
                resolved.add(a.label)
                log.append(f"The server finds no Work Item with the title '{a.title}', so there is nothing to delete. If you see one, delete it by hand.")
                gone += 1
                continue
            a.ref = found
            artifacts.set_ref(a.id, found)
        resp = admin.send("GET", f"/projects/{project}/workitems/{a.ref}", params={"fields[workitems]": "title"})
        if resp.status_code == 404:
            artifacts.mark_deleted(a.id)
            resolved.add(a.ref)
            log.append(f"{a.ref}: already gone")
            gone += 1
            continue
        if resp.status_code != 200:
            log.append(f"{a.ref}: could not be read ({resp.status_code}); left in place")
            continue
        title = ((resp.json().get("data") or {}).get("attributes") or {}).get("title", "")
        if not title.startswith(f"[PAVS-{a.run_id}]"):
            log.append(f"{a.ref}: title no longer carries the test tag, so it was NOT deleted")
            continue
        safe.append(a)
    if safe:
        try:
            resp = admin.send("DELETE", f"/projects/{project}/workitems", json={
                "data": [{"type": "workitems", "id": f"{project}/{a.ref}"} for a in safe]}, write_auth=auth)
        except (WriteNotAuthorized, PavsError) as exc:
            log.append(f"delete refused: {exc}")
        else:
            if 200 <= resp.status_code < 300:
                for a in safe:
                    artifacts.mark_deleted(a.id)
                    resolved.add(a.ref)
            else:
                log.append(f"delete failed: {classify(resp)[1]}")
    leftovers = sorted(a.label for a in items if a.label not in resolved)
    return len(resolved) - gone, leftovers, log

"""Workflow Testing: from the checks of a plan and the workflow that was read to scenarios for temporary Work Items. No AI.

For every transition a requirement allows: first what must be refused (a demanded field left out, a demanded link left out, a linked
Work Item in a status that is not accepted), then the transition itself. For every transition a requirement forbids: the attempt.
Nothing is written here, and nothing is guessed: what this program cannot prepare is named in the scenario.
"""
from __future__ import annotations

from ...domain.requirements import CheckKind, CheckSpec, Expectation, TestCase
from ...domain.workflow import LinkNeed, Scenario, ScenarioKind
from ..testing.behaviour import Behaviour
from ..testing.view import DYNAMIC_ROLES, ConfigView, norm

# Condition names as Polarion registers them (workflow-hivemodule.xml of 2606), with the older names it still accepts
_X = "com.polarion.xray.workflow.condition."
LINKED_ITEM = {"LinkedWorkItem", "LinkedWorkItemType", _X + "LinkedWorkItemTypeCondition"}
LINKED_STATUS = {"LinkedWorkItemsStatus", "LinkedWorkitemsStatus", _X + "LinkedWorkitemsCondition"}
LINK_FIELD = "linkedWorkItems"
NO_REST = "the REST API is not signed in for this environment (it needs a Personal Access Token), and test data is only created through it"


def plan_scenarios(cases: list[TestCase], view: ConfigView, labels: dict[str, str], accounts: set[str], rest: bool) -> list[Scenario]:
    """`accounts`: roles with a usable test account. `rest`: whether test data can be created on this connection at all."""
    found: dict[str, Scenario] = {}

    def add(s: Scenario, case: TestCase, decides: bool) -> None:
        s = found.setdefault(s.id, s)
        for known, new, wanted in ((s.case_ids, case.id, True), (s.decides, case.id, decides), (s.requirements, labels.get(case.requirement_id, ""), True)):
            if wanted and new and new not in known:
                known.append(new)
    for c in cases:
        for s, decides in _for_check(c.check, view, accounts):
            if not rest and not s.why_not:
                s.why_not = NO_REST
            add(s, c, decides)
    return sorted(found.values(), key=lambda s: (not s.negative, s.kind == ScenarioKind.PERMISSION))     # what must be refused comes first


def _for_check(spec: CheckSpec, view: ConfigView, accounts: set[str]) -> list[tuple[Scenario, bool]]:
    if spec.kind == CheckKind.PERMISSION:
        return _permission(spec, view, accounts)
    if spec.kind not in (CheckKind.TRANSITION, CheckKind.ACTION_REQUIRES_FIELD):
        return []
    w = _workflow(spec, view)
    if w is None or not w.get("target_type"):
        return []                               # the comparison with the configuration already says what is wrong
    if spec.kind == CheckKind.ACTION_REQUIRES_FIELD:
        return _demanded_field(spec, view, w)
    a, b = (view.resolve_status(spec.target[k], w["target_type"]) for k in ("from_status", "to_status"))
    if a is None or b is None:
        return []
    if spec.expect == Expectation.BLOCKED:
        return [(_blocked(w, a, b), True)]
    hit = next((t for t in w["transitions"] if t["from"] == a and t["to"] == b), None)
    if hit is None:
        return []
    needs = _Needs(view, w, hit)
    return [(s, False) for s in needs.negatives()] + [(needs.positive(), True)]


def _workflow(spec: CheckSpec, view: ConfigView) -> dict | None:
    """The same workflow the comparison with the configuration uses (executor._workflow_for)."""
    name = spec.target.get("type")
    if name:
        tid = view.resolve_type(name)
        return view.workflow(tid) if tid else None
    return next((w for w in view.workflows() if w["prototype"] == "WorkItem"), None)


def _blocked(w: dict, a: str, b: str) -> Scenario:
    t, from_here = w["target_type"], {x["action"] for x in w["transitions"] if x["from"] == a and x["to"] != b}
    leads = [x["action"] for x in w["transitions"] if x["to"] == b and x["action"] not in from_here]    # an action that goes elsewhere from here is no attempt
    return Scenario(id=f"W-{t}-{a}-to-{b}-blocked", kind=ScenarioKind.BLOCKED_TRANSITION, title=f"{t}: try to get from '{a}' to '{b}'",
                    expected=f"refused, the status stays '{a}'", wi_type=t, from_status=a, to_status=b, try_actions=list(dict.fromkeys(leads)),
                    required_fields=sorted({f for x in w["actions"] if x["id"] in leads for f in x["required_fields"]} - {LINK_FIELD}))


def _demanded_field(spec: CheckSpec, view: ConfigView, w: dict) -> list[tuple[Scenario, bool]]:
    act = view.resolve_action(spec.target["action"], w)
    f = view.resolve_field(spec.target["field"], w["target_type"])
    hit = next((t for t in w["transitions"] if act and t["action"] == act["id"]), None)
    if hit is None or f is None:
        return []
    needs = _Needs(view, w, hit)
    return [(needs.without_field(f["id"]), True), (needs.positive(), False)] if f["id"] in needs.fields else []


def _permission(spec: CheckSpec, view: ConfigView, accounts: set[str]) -> list[tuple[Scenario, bool]]:
    parts = str(spec.target.get("permission", "")).rsplit(".", 2)
    role = view.resolve_role(str(spec.target.get("role", "")))
    if role is None or role in DYNAMIC_ROLES or len(parts) < 3 or (parts[-2], parts[-1]) not in Behaviour.SUPPORTED or spec.expect not in (Expectation.GRANTED, Expectation.DENIED):
        return []
    ok = spec.expect == Expectation.GRANTED
    return [(Scenario(id=f"W-{role}-{parts[-2]}.{parts[-1]}-{spec.expect.value}", kind=ScenarioKind.PERMISSION, expected="allowed" if ok else "refused",
                      title=f"{parts[-2]}.{parts[-1]} as the test account of role '{role}'",
                      why_not="" if role in accounts else f"no test account with a token is set up for role '{role}'"), True)]


def _split(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


class _Needs:
    """Everything one action demands, sorted into what this program can prepare and what it cannot."""

    def __init__(self, view: ConfigView, w: dict, hit: dict) -> None:
        self.v, self.t, self.hit = view, w["target_type"], hit
        act = next((x for x in w["actions"] if x["id"] == hit["action"]), {"id": hit["action"], "required_fields": []})
        self.required = [f for f in act["required_fields"] if f != LINK_FIELD]
        self.prefill: list[str] = []
        self.needed: list[LinkNeed] = []                    # links without which the action must be refused
        self.wrong: list[LinkNeed] = []                     # links with which the action must be refused
        self.unprepared: list[str] = []
        self.effects = [self._call(x) for x in act.get("functions") or []]
        self.signature = act.get("signature_policy")
        if LINK_FIELD in act["required_fields"]:
            self._need_link("", False, "", "the required field 'linkedWorkItems'")
        for c in act.get("conditions") or []:
            self._condition(c)
        self._accepted_status([c["params"] for c in act.get("conditions") or [] if c["name"] in LINKED_STATUS])
        if act.get("required_roles"):
            self.unprepared.append(f"only for the roles {', '.join(act['required_roles'])}")

    @property
    def fields(self) -> list[str]:
        return list(dict.fromkeys(self.required + self.prefill))

    @staticmethod
    def _call(x: dict) -> str:
        script = x["params"].get("script") or x["params"].get("fileName") or ""
        return x["name"] + (f" ({script})" if script else "")

    def _condition(self, c: dict) -> None:
        name, p = c["name"], c["params"]
        if name == "FieldNonEmpty" and p.get("field.name") and p.get("negate") != "true":
            self.prefill.append(p["field.name"])
        elif name in LINKED_ITEM:
            self._need_link(p.get("link.role", ""), p.get("backlink") == "true", p.get("target.work.item.type", ""), self._call(c))
        elif name in LINKED_STATUS:
            self._wrong_status(p, self._call(c))
        else:
            self.unprepared.append(self._call(c))

    def _pairs(self, role: dict) -> list[tuple[str, str]]:
        """(from type, to type) a link role allows; no rule means every type."""
        types = [t["id"] for t in self.v.types()]
        rules = role.get("rules") or [("", "")]
        return [(a, b) for f, t in rules for a in (_split(f) or types) for b in (_split(t) or types)]

    def _other_type(self, role: dict, back: bool, wanted: str = "") -> str | None:
        others = [(a if back else b) for a, b in self._pairs(role) if (b if back else a) == self.t]
        return wanted if wanted in others else None if wanted else self.t if self.t in others else next(iter(others), None)

    def _need_link(self, role_id: str, back: bool, wanted: str, what: str) -> None:
        for r in self.v.link_roles():
            other = self._other_type(r, back, wanted) if role_id in ("", r["id"]) else None
            if other:
                self.needed.append(LinkNeed(role=r["id"], back=back, other_type=other))
                return
        self.unprepared.append(f"{what}: no configured link role fits")

    def _wrong_status(self, p: dict, what: str) -> None:
        """New Work Items have no links, so the condition is met. It is only tested by adding a link that must block the action."""
        valid = {norm(s) for s in _split(p.get("valid.states"))}
        for back, key in ((False, "link.roles"), (True, "back.link.roles")):
            for rid in _split(p.get(key)):
                r = next((x for x in self.v.link_roles() if x["id"] == rid), None)
                other = self._other_type(r, back) if r else None
                bad = next((s["id"] for s in self.v.statuses(other) if norm(s["id"]) not in valid), None) if other else None
                if bad:
                    self.wrong.append(LinkNeed(role=rid, back=back, other_type=other, other_status=bad))
                    return

    def _accepted_status(self, conditions: list[dict]) -> None:
        """A link that must exist also has to satisfy the conditions on the status of linked Work Items."""
        for n in self.needed:
            lists = [{norm(s) for s in _split(p.get("valid.states"))} for p in conditions if n.role in _split(p.get("back.link.roles" if n.back else "link.roles"))]
            if not lists:
                continue
            fits = [s["id"] for s in self.v.statuses(n.other_type) if all(norm(s["id"]) in x for x in lists)]
            if fits:
                n.other_status = fits[0]
            else:
                self.unprepared.append(f"no status of '{n.other_type}' is accepted for the link '{n.role}'")

    # ------------------------------------------------------------------ scenarios
    def _scenario(self, kind: ScenarioKind, key: str, title: str, expected: str, **kw) -> Scenario:
        h = self.hit
        base = dict(required_fields=self.required, prefill=self.prefill, links=self.needed) | kw
        return Scenario(id=f"W-{self.t}-{h['from']}-{h['action']}-{key}", kind=kind, title=f"{self.t}: '{h['action']}' in '{h['from']}' {title}", expected=expected,
                        wi_type=self.t, from_status=h["from"], to_status=h["to"], action=h["action"], conditions=self.unprepared, side_effects=self.effects,
                        why_not="the action needs an electronic signature, which this program never gives" if self.signature else "", **base)

    def positive(self) -> Scenario:
        return self._scenario(ScenarioKind.ALLOWED, "allowed", "with everything it demands", f"the status becomes '{self.hit['to']}'")

    def without_field(self, f: str) -> Scenario:
        return self._scenario(ScenarioKind.MISSING_FIELD, f"without-{f}", f"without the field '{f}'", f"refused, the status stays '{self.hit['from']}'", field=f,
                              required_fields=[x for x in self.required if x != f], prefill=[x for x in self.prefill if x != f])

    def negatives(self) -> list[Scenario]:
        stays = f"refused, the status stays '{self.hit['from']}'"
        out = [self.without_field(f) for f in self.fields]
        for i, n in enumerate(self.needed):
            out.append(self._scenario(ScenarioKind.MISSING_LINK, f"without-link-{n.role}{'-back' * n.back}", f"without {n.describe()}", stays, links=self.needed[:i] + self.needed[i + 1:]))
        for n in self.wrong:
            out.append(self._scenario(ScenarioKind.WRONG_LINK_STATUS, f"with-{n.role}{'-back' * n.back}-{n.other_status}", f"with {n.describe()}", stays, links=self.needed + [n]))
        return out

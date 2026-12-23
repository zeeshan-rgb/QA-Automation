"""Configuration Validation: what the requirements demand, next to what the project really has. No AI.

Before the approval it maps every name in a check to the configuration (found, not found with similar names, or not readable)
and says how the check will be done. After the run it groups the results of the test engine by configuration area.
It counts verdicts; it never makes one.
"""
from __future__ import annotations

from difflib import get_close_matches

from ...domain.agents import AreaComparison, CheckMethod
from ...domain.requirements import CheckKind, ConfigRef, Requirement, TestCase
from ...domain.testing import CheckResult
from ..testing.methods import method_for
from ..testing.scenarios import GROUP as SCENARIOS
from ..testing.view import BUILTIN_FIELDS, DYNAMIC_ROLES, SPECIAL_ROLES, ConfigView, norm

AREAS = ("Roles", "Permissions", "Work Item types", "Fields", "Enumerations", "Workflow", "Link roles and traceability", "Documents", "User interface", "Other")
KIND_AREA = {
    CheckKind.ROLE_EXISTS: "Roles", CheckKind.ROLE_ASSIGNED: "Roles", CheckKind.PERMISSION: "Permissions", CheckKind.TYPE_EXISTS: "Work Item types",
    CheckKind.FIELD_EXISTS: "Fields", CheckKind.FIELD_REQUIRED: "Fields", CheckKind.FIELD_READ_ONLY: "Fields",
    CheckKind.ENUM_CONTAINS: "Enumerations", CheckKind.STATUS_EXISTS: "Workflow", CheckKind.TRANSITION: "Workflow",
    CheckKind.ACTION_REQUIRES_FIELD: "Workflow", CheckKind.LINK_ROLE_EXISTS: "Link roles and traceability",
    CheckKind.TRACEABILITY: "Link roles and traceability", CheckKind.DOCUMENT_TYPE_EXISTS: "Documents",
    CheckKind.UI_MENU_ENTRY: "User interface", CheckKind.UI_LINK_SHOWN: "User interface", CheckKind.UI_FIELD_SHOWN: "User interface",
    CheckKind.CUSTOM: "Other",
}
HEALTH_AREA = {"H01": "Workflow", "H02": "Workflow", "H03": "Workflow", "H04": "Workflow", "H05": "Workflow", "H06": "Workflow", "H07": "Enumerations",
               "H08": "Enumerations", "H09": "Fields", "H10": "Link roles and traceability", "H11": "Roles", "H12": "Permissions", "H13": "Documents",
               "H14": "Fields", "H15": "Permissions", "H16": "Permissions", "H17": "Documents",
               "U01": "User interface", "U02": "User interface", "U03": "User interface", "U04": "User interface", "U05": "User interface"}
# target -> (kind of element, inspected area, lists that hold it)
ELEMENT = {"role": ("role", "roles", ("roles",)), "type": ("type", "types", ("types",)), "from_type": ("type", "types", ("types",)),
           "to_type": ("type", "types", ("types",)), "field": ("field", "fields", ("effective", "layers")),
           "enum": ("enumeration", "enumerations", ("enumerations",)), "status": ("status", "workflow", ("effective",)),
           "from_status": ("status", "workflow", ("effective",)), "to_status": ("status", "workflow", ("effective",)),
           "action": ("workflow action", "workflow", ("effective",)), "link_role": ("link role", "links", ("link_roles",)),
           "document_type": ("document type", "documents", ("document_types",))}


def resolve_target(name: str, value: str, view: ConfigView, target: dict) -> str | None:
    """The configured id behind a name in a check, or None."""
    tid = view.resolve_type(target.get("type"))
    if name == "role":
        return view.resolve_role(value)
    if name in ("type", "from_type", "to_type"):
        return view.resolve_type(value)
    if name == "field":
        f = view.resolve_field(value, tid)
        return f["id"] if f else None
    if name in ("status", "from_status", "to_status"):
        return next((s for s in (view.resolve_status(value, t) for t in ([tid] if tid else [x["id"] for x in view.types()])) if s), None)
    if name == "action":
        a = view.resolve_action(value, view.workflow(tid) if tid else None)
        return a["id"] if a else None
    if name == "link_role":
        r = view.resolve_link_role(value)
        return r["id"] if r else None
    if name == "document_type":
        return view.resolve_document_type(value)
    if name == "enum":
        return view.resolve_enum(value, tid)[0]
    return None


def _candidates(name: str, view: ConfigView, target: dict) -> list[dict]:
    tid = view.resolve_type(target.get("type"))
    if name == "role":
        return view.roles()
    if name in ("type", "from_type", "to_type"):
        return view.types()
    if name == "field":
        return view.fields_for(tid) + [{"id": k, "name": v} for k, v in BUILTIN_FIELDS.items()]
    if name in ("status", "from_status", "to_status"):
        return [s for t in ([tid] if tid else [x["id"] for x in view.types()]) for s in view.statuses(t)]
    if name == "action":
        w = view.workflow(tid) if tid else None
        return w["actions"] if w else []
    if name == "link_role":
        return view.link_roles()
    if name == "document_type":
        return view.document_types()
    return [{"id": e["enum_id"], "name": e["enum_id"].rsplit("/", 1)[-1]} for e in view.enumerations()]


def similar(name: str, value: str, view: ConfigView, target: dict) -> list[str]:
    """Configured names that look like the one that was not found: usually a typing error in the requirement."""
    spellings: dict[str, str] = {}
    for c in _candidates(name, view, target):
        for s in (c["id"], c.get("name")):
            if s:
                spellings.setdefault(norm(s), c["id"])
    n = norm(value)
    hits = get_close_matches(n, spellings, n=5, cutoff=0.75) + [s for s in spellings if len(n) >= 4 and len(s) >= 4 and (n in s or s in n)]
    return list(dict.fromkeys(spellings[h] for h in hits))[:3]


def map_names(cases: list[TestCase], view: ConfigView) -> dict[str, list[ConfigRef]]:
    """{requirement id: configuration elements its checks talk about}. Informational, not a result."""
    out: dict[str, list[ConfigRef]] = {}
    seen: set[tuple] = set()
    for c in cases:
        t = c.check.target
        for name, (kind, area, lists) in ELEMENT.items():
            value = t.get(name)
            if not value or not isinstance(value, str):
                continue
            key = (c.requirement_id, kind, norm(value), norm(t.get("type")) if kind in ("field", "status", "workflow action") else "")
            if key in seen:
                continue
            seen.add(key)
            readable = any(view.has_data(area, x) for x in lists)
            if kind == "role" and norm(value) in {norm(r) for r in (*SPECIAL_ROLES, *DYNAMIC_ROLES)}:
                ref = ConfigRef(kind=kind, name=value, resolved_id=value, in_snapshot=True, area=area)          # built into Polarion
            else:
                found = resolve_target(name, value, view, t)
                if found is None and not readable:
                    ref = ConfigRef(kind=kind, name=value, area=area, in_snapshot=None)
                else:
                    ref = ConfigRef(kind=kind, name=value, area=area, resolved_id=found, in_snapshot=found is not None,
                                    suggestions=[] if found else similar(name, value, view, t))
            out.setdefault(c.requirement_id, []).append(ref)
    return out


def choose_methods(cases: list[TestCase], view: ConfigView, soap: bool, ui: bool = False) -> dict[str, CheckMethod]:
    """{check id: how it will be done on this server, or why it cannot be done}. Kept with the run, because a requirement
    set can be used for several servers."""
    out = {}
    for c in cases:
        m = method_for(c.check, view, soap, ui)
        out[c.id] = CheckMethod(testability=m.testability, mechanism=m.mechanism, detail=m.detail)
    return out


def compare(results: list[CheckResult], cases: list[TestCase]) -> list[AreaComparison]:
    """The engine's results per configuration area: demanded by the requirements, and consistent in itself."""
    kinds = {c.id: c.check.kind for c in cases}
    out = {a: AreaComparison(area=a) for a in AREAS}
    for r in results:
        demanded = r.check_id in kinds or r.group == SCENARIOS
        area = "Workflow" if r.group == SCENARIOS else KIND_AREA.get(kinds[r.check_id]) if demanded else HEALTH_AREA.get(r.check_id.split(":", 1)[0])
        if area is None:
            continue
        counts = out[area].requirement_results if demanded else out[area].health_results
        counts[r.status.value] = counts.get(r.status.value, 0) + 1
        if r.status.value in ("fail", "error"):
            out[area].differences.append((f"{r.requirement_label}: " if r.requirement_label else "") + f"{r.name} - expected: {r.expected}; found: {r.actual}")
    return list(out.values())


def untested(requirements: list[Requirement], results: list[CheckResult]) -> list[str]:
    """Requirements for which no check reached a verdict. Silence must not look like success."""
    decided = {r.requirement_id for r in results if r.status.value in ("pass", "partial_pass", "fail")}
    return [r.label for r in requirements if r.id not in decided]

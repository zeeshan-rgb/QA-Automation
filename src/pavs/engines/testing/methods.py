"""Which method the test engine will use for a check on THIS server, known before anything runs.

It mirrors what `executor.py` needs for each kind of check; `tests/test_agents_stage2.py` compares both for every release,
so a prediction and the executed check cannot drift apart unnoticed. A prediction is never a result.
"""
from __future__ import annotations

from dataclasses import dataclass

from ...domain.requirements import UI_KINDS, CheckKind, CheckSpec, Testability
from . import ui_checks
from .view import DYNAMIC_ROLES, ConfigView, norm

# kind -> (inspected area, lists of which one must have data, what is compared)
NEEDS: dict[CheckKind, tuple[str, tuple[str, ...], str]] = {
    CheckKind.ROLE_EXISTS: ("roles", ("roles",), "role list"),
    CheckKind.ROLE_ASSIGNED: ("roles", ("assignments",), "role assignments"),
    CheckKind.TYPE_EXISTS: ("types", ("types",), "Work Item types"),
    CheckKind.FIELD_EXISTS: ("fields", ("effective", "layers"), "field definitions"),
    CheckKind.FIELD_REQUIRED: ("fields", ("effective", "layers"), "field definitions"),
    CheckKind.ENUM_CONTAINS: ("enumerations", ("enumerations",), "enumerations"),
    CheckKind.STATUS_EXISTS: ("workflow", ("effective",), "workflow definitions"),
    CheckKind.TRANSITION: ("workflow", ("effective",), "workflow definitions"),
    CheckKind.ACTION_REQUIRES_FIELD: ("workflow", ("effective",), "workflow definitions"),
    CheckKind.LINK_ROLE_EXISTS: ("links", ("link_roles",), "link roles"),
    CheckKind.DOCUMENT_TYPE_EXISTS: ("documents", ("document_types",), "document types"),
    CheckKind.TRACEABILITY: ("links", ("link_roles",), "link roles and the links of the Work Items"),
}


@dataclass(frozen=True)
class Method:
    testability: Testability
    mechanism: str = ""
    detail: str = ""                    # why it is blocked, or what limits the result


def _read_by(view: ConfigView, area: str) -> str:
    sec = view.section(area)
    names = [p.value.upper() for p in sec.providers] if sec else []
    return f" (read through {', '.join(names)})" if names else ""


def _blocked(view: ConfigView, area: str) -> Method:
    return Method(Testability.BLOCKED, "", view.why_missing(area))


def method_for(spec: CheckSpec, view: ConfigView, soap: bool, ui: bool = False) -> Method:
    """`ui`: pages will be opened in the browser during this run."""
    if spec.kind in UI_KINDS:
        why = ui_checks.why_not(spec) or ("" if ui else ui_checks.NO_PAGES)
        return Method(Testability.BLOCKED, "", why) if why else Method(Testability.EXECUTABLE, ui_checks.MECHANISM, "decided from the pages named in this run")
    if spec.kind == CheckKind.PERMISSION:
        return _permission(spec, view, soap)
    if spec.kind == CheckKind.FIELD_READ_ONLY:
        if not any(r["kind"] == "read_only" for r in view.items("field_rules", "rules")):
            return _blocked(view, "field_rules")
        return Method(Testability.EXECUTABLE, "read-only field rules" + _read_by(view, "field_rules"), "these rules only affect the user interface")
    need = NEEDS.get(spec.kind)
    if need is None:
        return Method(Testability.NOT_TESTABLE, "", "no automatic mechanism exists for this check")
    area, lists, what = need
    if not any(view.has_data(area, name) for name in lists):
        return _blocked(view, area)
    return Method(Testability.EXECUTABLE, what + _read_by(view, area))


def _permission(spec: CheckSpec, view: ConfigView, soap: bool) -> Method:
    name = str(spec.target.get("role", ""))
    role = view.resolve_role(name) or next((d for d in DYNAMIC_ROLES if norm(d) == norm(name)), None)
    rules = view.has_data("permissions", "rules")
    if role is None:
        if not view.has_data("roles", "roles"):
            return _blocked(view, "roles")
        return Method(Testability.EXECUTABLE, "role list" + _read_by(view, "roles"), "the role does not exist in this project, so the check will fail")
    if soap and view.role_holders(role):
        return Method(Testability.EXECUTABLE, "the server's own answer (SOAP hasPermission)")
    if rules:
        why = "no user holds this role" if soap else "SOAP is not signed in"
        return Method(Testability.EXECUTABLE, "permission files" + _read_by(view, "permissions"), f"not confirmed by the server: {why}")
    why = "no user holds this role, so the server cannot be asked, and " if soap else "SOAP is not signed in, and "
    return Method(Testability.BLOCKED, "", why + "the permission files were not read: " + view.why_missing("permissions"))

"""Polarion Discovery: a plain statement of what this server and project offer, and what could not be read.

No AI and no requests of its own: it reports what `polarion/connection.py` detected and `engines/inspection` read.
"""
from __future__ import annotations

from ...domain.agents import AreaCoverage, DiscoveryReport
from ...domain.config import ConfigSnapshot
from ...domain.enums import CapabilityStatus
from ...domain.errors import ConfigurationError
from ...domain.models import ServerProfile

USEFUL = (CapabilityStatus.SUPPORTED, CapabilityStatus.PARTIAL)
LIMIT = 40


def ensure_reachable(profile: ServerProfile | None) -> None:
    """A server that did not answer has not been inspected: stop instead of planning on nothing."""
    if profile is not None and not profile.reachable:
        raise ConfigurationError("The server cannot be reached, so nothing was inspected. " + " ".join(profile.errors[:2]))


def build_report(profile: ServerProfile, snap: ConfigSnapshot, changes: list[str] | None = None, changes_since: str = "") -> DiscoveryReport:
    if not any(s.count() for s in snap.sections):
        states = "; ".join(f"{p.kind.value.upper()}: {p.detail or p.state.value}" for p in profile.providers)
        raise ConfigurationError(f"Nothing could be read from project '{snap.project_id}'. {states}")
    v = profile.version
    live = next((s for s in v.signals if "rest-spec" in s.source), None)
    known = {p.id: p for p in profile.projects}
    warnings = list(profile.warnings) + list(v.warnings)
    if known and snap.project_id not in known:
        warnings.append(f"Project '{snap.project_id}' is not in the list of projects this sign-in can see.")
    if v.release and v.confidence < 0.6:
        warnings.append(f"The release was recognised with low confidence ({v.confidence:.0%}).")
    return DiscoveryReport(
        release=v.release, internal_version=v.internal_version or "", build=v.build or "", confidence=v.confidence, adapter=profile.adapter,
        signals=[f"{s.source}: {s.value}" for s in v.signals],
        api=(f"the server's own OpenAPI specification ({live.value})" if live else
             "the documented endpoint list of this release (the server does not publish its specification)"),
        project_id=snap.project_id, project_name=known[snap.project_id].name if snap.project_id in known else "",
        providers={p.kind.value.upper(): p.state.value.replace("_", " ") + (f": {p.detail}" if p.detail else "") for p in profile.providers},
        areas=[AreaCoverage(area=s.area, title=s.title, status=s.status.value, found=s.count(), providers=[p.value.upper() for p in s.providers],
                            gaps=[f"{g.item}: {g.reason}" + (f" - {g.remedy}" if g.remedy else "") for g in s.gaps] + s.errors) for s in snap.sections],
        capabilities_usable=sum(c.status in USEFUL for c in profile.capabilities), capabilities_total=len(profile.capabilities),
        unavailable=[f"{c.title}: {c.detail or c.status.value}" for c in profile.capabilities if c.status not in USEFUL],
        warnings=list(dict.fromkeys(warnings)), changes=_cap(changes or []), changes_since=changes_since)


def _cap(lines: list[str]) -> list[str]:
    return lines[:LIMIT] + ([f"... and {len(lines) - LIMIT} more"] if len(lines) > LIMIT else [])

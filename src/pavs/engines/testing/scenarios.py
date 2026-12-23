"""Runs approved workflow scenarios on temporary Work Items: first everything that must be refused, then what must work.

The verdict comes from what the server answered and from the status that was read back afterwards. That something was refused is
not enough: it must have been refused for the tested reason. The server's words show that, or the same action working later once
the missing part is there. If neither does, the result is a partial pass.
"""
from __future__ import annotations

from typing import Callable

from ...domain.enums import TestStatus
from ...domain.errors import PavsError
from ...domain.testing import CheckResult
from ...domain.workflow import Scenario, ScenarioKind
from .behaviour import Behaviour, BResult
from .calls import Watch, watch
from .view import norm

GROUP = "Workflow tests"
LINK_WORDS = ("link", "verkn")          # in a refusal; Polarion answers in the language of the account


def run_scenarios(beh: Behaviour, scenarios: list[Scenario], user_id: str | None, report: Callable[[str, int], None]) -> list[CheckResult]:
    """Results that belong to a check are left in `beh.decided`, where the engine merges them; the others are returned."""
    todo = sorted((s for s in scenarios if s.kind != ScenarioKind.PERMISSION), key=lambda s: not s.negative)     # permissions run with their check
    done: dict[str, tuple[BResult, str]] = {}
    seen: dict[str, Watch] = {}
    for i, s in enumerate(todo):
        report(f"Trying workflow scenario {i + 1} of {len(todo)}: {s.title}", 30 + int(10 * i / len(todo)))
        with watch(beh.s, beh.created) as seen[s.id]:
            done[s.id] = _run(beh, s, user_id)
    worked = {(s.wi_type, s.from_status, s.action) for s in todo if s.kind == ScenarioKind.ALLOWED and done[s.id][0].status == TestStatus.PASS}
    out = []
    for s in todo:
        res, words = done[s.id]
        if s.action and s.negative and res.status == TestStatus.PASS:
            _reason(beh, s, res, words, (s.wi_type, s.from_status, s.action) in worked)
        for case_id in s.decides:
            beh.decided[case_id] = res
        own = seen[s.id].stamp(CheckResult(check_id=s.id, group=GROUP, name=s.title, status=res.status, requirement_label=", ".join(s.requirements), expected=s.expected,
                                           actual=res.actual, mechanism=res.mechanism, evidence=list(res.evidence)))
        beh.attempts.append(own)
        if not s.decides:
            out.append(own)
    return out


def _run(beh: Behaviour, s: Scenario, user_id: str | None) -> tuple[BResult, str]:
    scripts = [f"The server runs with this action: {', '.join(s.side_effects)}. Their effect is judged by what changed, not by a log file."] if s.side_effects and not s.negative else []
    if s.why_not:
        return BResult(TestStatus.BLOCKED, "not tried", [s.why_not]), ""
    try:
        if s.kind == ScenarioKind.BLOCKED_TRANSITION:
            return beh.refused_transition(s.wi_type, s.from_status, s.to_status, s.try_actions, s.required_fields, user_id), ""
        if s.kind == ScenarioKind.ALLOWED:
            res = beh.transition(s.wi_type, s.from_status, s.to_status, s.action, s.required_fields, user_id, s.prefill, s.links, s.conditions)
            res.evidence += scripts
            return res, ""
        return beh.refused_action(s.wi_type, s.from_status, s.action, s.required_fields, s.prefill, s.links, user_id, s.field)
    except PavsError as exc:        # one scenario must not stop the others; cleanup runs in any case
        return BResult(TestStatus.ERROR, f"the attempt was interrupted: {exc}", []), ""


def _reason(beh: Behaviour, s: Scenario, res: BResult, words: str, works_with_it: bool) -> None:
    """Was it refused because of the part that was left out?"""
    if s.kind == ScenarioKind.MISSING_FIELD:
        info = beh.view.resolve_field(s.field, s.wi_type) or {}
        named = any(n and n in norm(words) for n in (norm(s.field), norm(info.get("name"))))
    else:
        named = any(w in words.lower() for w in LINK_WORDS)
    if works_with_it:
        res.evidence.append("The same action worked on another test Work Item that had everything, so what was left out is the reason.")
    elif named:
        res.evidence.append("The server's answer names what is missing.")
    else:
        res.status = TestStatus.PARTIAL_PASS
        res.evidence.append("The answer does not name what is missing, and the action could not be shown to work with it. It may have been refused for another reason.")

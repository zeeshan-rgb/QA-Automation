"""Test Strategy: how well the plan covers each requirement, how much depends on it, and what is missing. The judgement uses fixed rules.

It never adds a check by itself: a test the requirement does not demand would report a defect that is none. It names the gap. A model
can be asked for the missing tests; its proposals go through the same validation as those of the Requirement Analyst, and a person ticks them.
"""
from __future__ import annotations

import re

from ...domain.agents import CheckMethod, RequirementStrategy, StrategyReport
from ...domain.requirements import CheckKind, Expectation, Finding, FindingKind, Polarity, Requirement, Testability, TestCase
from ...domain.workflow import Scenario, ScenarioKind
from ...llm.base import LlmRequest, Message
from .analyst import SYSTEM

RANK = {"high": 0, "medium": 1, "low": 2}
KINDS = ("positive", "negative", "boundary", "permission")
_REFUSED = (Expectation.ABSENT, Expectation.DENIED, Expectation.BLOCKED)
_LIMIT = re.compile(r"\b(?:at least|at most|no more than|not more than|more than|less than|fewer than|up to|minimum(?: of)?|maximum(?: of)?|exactly|within)\s+\d+", re.I)
_MEDIUM = (CheckKind.TRANSITION, CheckKind.ACTION_REQUIRES_FIELD, CheckKind.FIELD_REQUIRED, CheckKind.FIELD_READ_ONLY, CheckKind.ENUM_CONTAINS, CheckKind.TRACEABILITY, CheckKind.ROLE_ASSIGNED)


def kind_of(c: TestCase) -> str:
    if c.polarity == Polarity.BOUNDARY:
        return "boundary"
    if c.check.kind == CheckKind.PERMISSION:
        return "permission"
    return "negative" if c.check.expect in _REFUSED or c.polarity == Polarity.NEGATIVE else "positive"


def assess(requirements: list[Requirement], cases: list[TestCase], findings: list[Finding], methods: dict[str, CheckMethod], scenarios: list[Scenario],
           missing: dict[str, list[str]], accounts: set[str], changes: list[str]) -> StrategyReport:
    """`missing`: {requirement id: names the project does not have}, as reported by Configuration Validation. `changes`: since the last inspection."""
    denied = {c.check.target.get("permission") for c in cases if c.check.kind == CheckKind.PERMISSION and c.check.expect == Expectation.DENIED}
    granted = {c.check.target.get("permission") for c in cases if c.check.kind == CheckKind.PERMISSION and c.check.expect == Expectation.GRANTED}
    out = []
    for r in requirements:
        mine = [c for c in cases if c.requirement_id == r.id]
        ids = {c.id for c in mine}
        tried = [s for s in scenarios if ids.intersection(s.case_ids)]
        kinds = dict.fromkeys(KINDS, 0)
        for c in mine:
            kinds[kind_of(c)] += 1
        kinds["negative"] += sum(s.negative for s in tried)
        level, why, gaps = 2, [], []

        def rate(to: str, reason: str) -> None:
            nonlocal level
            level = min(level, RANK[to])
            why.append(reason)
        refused = [c for c in mine if c.check.expect == Expectation.DENIED]
        if refused:
            rate("high", "it keeps somebody from doing something: a mistake opens access and nobody notices")
        if any(c.check.kind == CheckKind.TRANSITION and c.check.expect == Expectation.BLOCKED for c in mine):
            rate("high", "it forbids a way through the workflow")
        if any(f.kind == FindingKind.CONFLICT for f in findings if r.id == f.requirement_id or r.id in f.related):
            rate("high", "it contradicts another requirement")
        if missing.get(r.id):
            rate("high", f"the project does not have what it names: {', '.join(missing[r.id][:5])}")
        if level == 2 and any(c.check.kind in _MEDIUM or c.check.kind == CheckKind.PERMISSION for c in mine):
            rate("medium", "it depends on the workflow, on rules for fields or on links")
        names = {str(v).lower() for c in mine for v in c.check.target.values() if isinstance(v, str) and len(v) > 2}
        moved = [x for x in changes if any(re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", x.lower()) for n in names)]
        if moved:
            rate("high" if level < 2 else "medium", f"its configuration changed since the last inspection: {moved[0]}")
        if not mine:
            rate("medium", "nothing would notice a mistake")
            gaps.append("No automatic check could be derived. Word it more precisely, or test it by hand.")
        stuck = [c for c in mine if c.id in methods and methods[c.id].testability != Testability.EXECUTABLE]
        if stuck and len(stuck) == len(mine):
            gaps.append(f"None of its checks can be done on this server: {methods[stuck[0].id].detail}")
        ways = [c for c in mine if c.check.kind == CheckKind.TRANSITION]
        if ways and all(c.check.expect == Expectation.ALLOWED for c in ways) and not any(s.negative for s in tried):
            gaps.append("Only the allowed way is tested. Nothing shows that another way is closed.")
        for c in refused:
            if c.check.target.get("permission") not in granted:
                gaps.append(f"Only the refusal is tested ({_right(c)}). Without somebody who may do it, a refusal can have another reason.")
            if c.check.target.get("role") not in accounts and not any(s.kind == ScenarioKind.PERMISSION and not s.why_not for s in tried):
                gaps.append(f"There is no test account for the role '{c.check.target.get('role')}', so the refusal is read from the configuration and not tried.")
        for c in mine:
            if c.check.kind == CheckKind.PERMISSION and c.check.expect == Expectation.GRANTED and c.check.target.get("permission") not in denied:
                gaps.append(f"Nothing tests who must not have it ({_right(c)}).")
        limit = _LIMIT.search(" ".join([r.text, *r.acceptance_criteria]))
        if limit and not kinds["boundary"]:
            gaps.append(f"It names a limit ('{limit[0]}'), and no check looks at the values around it.")
        out.append(RequirementStrategy(requirement_id=r.id, requirement_label=r.label, risk=next(k for k, v in RANK.items() if v == level), why=why or ["it only asks whether something exists"],
                                       kinds={k: v for k, v in kinds.items() if v}, gaps=list(dict.fromkeys(gaps))))
    return StrategyReport(requirements=sorted(out, key=lambda x: RANK[x.risk]))


def _right(c: TestCase) -> str:
    return ".".join(str(c.check.target.get("permission", "")).rsplit(".", 2)[-2:])


def ask_for(req: LlmRequest, gaps: dict[str, list[str]]) -> LlmRequest:
    """The request of the Requirement Analyst, with the task narrowed to the gaps. `gaps`: {ref in the request: gaps}."""
    text = "\n".join(f"{ref}: {' '.join(g)}" for ref, g in gaps.items()).replace("<", "\\u003c")
    return LlmRequest(SYSTEM, (Message("user", f"{req.messages[0].text}\n<gaps>\n{text}\n</gaps>\nA test strategy review found these gaps. Propose only checks and manual scenarios that close them "
                                       "and that the requirement itself demands. Leave the other lists empty."),), schema=req.schema, schema_name=req.schema_name, max_output_tokens=req.max_output_tokens)

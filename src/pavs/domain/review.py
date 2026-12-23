"""What the independent QA Reviewer says about a plan and about results. It can hold a conclusion back and never creates one."""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field

from .enums import TestStatus


class Conclusion(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"
    NOT_TESTED = "NOT TESTED"
    NEEDS_REVIEW = "NEEDS REVIEW"               # there is an objection: a person has to look
    INCONCLUSIVE = "INCONCLUSIVE"               # the evidence does not carry a conclusion


def conclude(result: TestStatus | None, objections: bool, usable: bool) -> Conclusion:
    """The only place where a conclusion is made. PASS and FAIL come out only when the test engine put them in."""
    if result in (TestStatus.PASS, TestStatus.FAIL):
        if not usable:
            return Conclusion.INCONCLUSIVE if result == TestStatus.PASS else Conclusion.NEEDS_REVIEW
        return Conclusion.NEEDS_REVIEW if objections else Conclusion.PASS if result == TestStatus.PASS else Conclusion.FAIL
    if result == TestStatus.PARTIAL_PASS:
        return Conclusion.INCONCLUSIVE
    return Conclusion.BLOCKED if result in (TestStatus.BLOCKED, TestStatus.ERROR) else Conclusion.NOT_TESTED


class Basis(str, Enum):
    """What a result rests on, the strongest first."""
    TRIED = "really tried on the server"
    SERVER = "answer of the server"
    SEEN = "seen in the browser"
    DATA = "Work Items of the project"
    READ = "configuration as it was read"
    NONE = "-"


class PlanRemark(BaseModel):
    requirement_label: str = ""
    check_id: str = ""
    title: str = ""
    text: str


class PlanReview(BaseModel):
    """Remarks on the plan, before a person approves it. The plan itself is not changed."""
    checks: int = 0                             # how many were looked at
    remarks: list[PlanRemark] = Field(default_factory=list)
    questions: list[PlanRemark] = Field(default_factory=list)       # written by a model: advice


class ReviewedResult(BaseModel):
    check_id: str
    group: str = ""
    requirement_ids: list[str] = Field(default_factory=list)
    requirement_label: str = ""
    title: str = ""
    result: TestStatus                          # of the test engine; always kept next to the conclusion
    conclusion: Conclusion
    basis: Basis = Basis.NONE
    confirmed: list[str] = Field(default_factory=list)      # what the reviewer checked and found in order
    objections: list[str] = Field(default_factory=list)


class Contradiction(BaseModel):
    """Two findings that cannot both be true. Both are kept."""
    title: str
    requirement_label: str = ""
    checks: list[str] = Field(default_factory=list)
    first_source: str
    first: str
    second_source: str
    second: str
    reason: str = ""                            # where the difference can come from
    settled: str = ""                           # why one of them counts; empty: open, a person has to decide


class RequirementConclusion(BaseModel):
    requirement_id: str
    requirement_label: str = ""
    conclusion: Conclusion
    why: list[str] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list)         # check ids of the results it rests on


class ResultReview(BaseModel):
    test_run_id: str = ""
    results: list[ReviewedResult] = Field(default_factory=list)
    contradictions: list[Contradiction] = Field(default_factory=list)
    requirements: list[RequirementConclusion] = Field(default_factory=list)

    def of(self, check_id: str) -> ReviewedResult | None:
        return next((r for r in self.results if r.check_id == check_id), None)

    @property
    def open(self) -> list[Contradiction]:
        return [c for c in self.contradictions if not c.settled]

    @property
    def held_back(self) -> list[ReviewedResult]:
        """Results of the engine that said PASS or FAIL, and the reviewer does not say so."""
        return [r for r in self.results if r.result in (TestStatus.PASS, TestStatus.FAIL) and r.conclusion in (Conclusion.NEEDS_REVIEW, Conclusion.INCONCLUSIVE)]

    def counts(self) -> dict[str, int]:
        out = {c.value: 0 for c in Conclusion}
        for r in self.requirements:
            out[r.conclusion.value] += 1
        return {k: v for k, v in out.items() if v}

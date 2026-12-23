"""Agent runs, plans, approvals and AI provider settings.

Nothing here can hold a verdict: PASS and FAIL live in `domain.testing` and come only from executed checks.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

from .browser import UiInspection, UiTarget
from .evidence import Defect, EvidenceReport
from .models import utcnow
from .requirements import ConfigRef, Testability
from .workflow import Scenario


def _id() -> str:
    return uuid.uuid4().hex[:12]


# ---------------------------------------------------------------- AI providers
class ProviderType(str, Enum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GEMINI = "gemini"
    NVIDIA = "nvidia"
    OLLAMA = "ollama"
    COMPATIBLE = "openai_compatible"


LOOPBACK = ("localhost", "127.0.0.1", "::1")


class LlmProviderConfig(BaseModel):
    """One configured AI provider. The API key is NOT here: it is in the credential vault."""
    id: str = Field(default_factory=_id)
    name: str
    type: ProviderType
    base_url: str
    model: str = ""
    enabled: bool = True
    is_default: bool = False
    fallback_id: str | None = None      # used only because a person chose it: it decides where the text may go
    context_tokens: int = Field(default=32_000, ge=2_000, le=2_000_000)
    max_output_tokens: int = Field(default=8_000, ge=256, le=16_000)
    timeout_seconds: float = Field(default=180, ge=5, le=1_800)
    consent_by: str = ""                # who confirmed that requirement text may be sent to this address
    consent_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("a name is needed")
        return v

    @field_validator("base_url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        u = urlparse(v)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("enter a full address, for example https://api.example.com/v1")
        if u.username or u.password:
            raise ValueError("do not put a user name or password in the address")
        if u.query or u.fragment:
            raise ValueError("the address must not contain '?' or '#'")
        if u.scheme == "http" and u.hostname.lower() not in LOOPBACK:
            raise ValueError("http is only allowed for this computer (localhost); use https for any other address")
        return v

    @model_validator(mode="after")
    def _room_for_input(self) -> "LlmProviderConfig":
        if self.max_output_tokens > self.context_tokens // 2:
            raise ValueError("the answer size may be at most half of the context size")
        return self

    @property
    def is_local(self) -> bool:
        return (urlparse(self.base_url).hostname or "").lower() in LOOPBACK

    @property
    def usable(self) -> bool:
        return self.enabled and bool(self.model) and (self.is_local or self.consent_at is not None)


class LlmCall(BaseModel):
    """One request to a model, as logged. The excerpts are redacted before they are stored."""
    run_id: str = ""
    agent: str = ""
    provider_id: str
    provider: str
    model: str
    at: datetime = Field(default_factory=utcnow)
    duration_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    outcome: str = "ok"                 # ok, or the kind of error
    detail: str = ""
    request_excerpt: str = ""
    response_excerpt: str = ""


class TokenUsage(BaseModel):
    calls: int = 0
    failed_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


# ---------------------------------------------------------------- agent runs
class ExecutionMode(str, Enum):
    INSPECT = "inspect"                 # A: read-only
    CONTROLLED = "controlled"           # B: temporary test data after approval
    CONFIGURE = "configure"             # C: configuration changes, each approved on its own


class RunStatus(str, Enum):
    CREATED = "created"
    ANALYSING = "analysing"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class EventKind(str, Enum):
    """Who or what produced an entry. The UI shows it, so advice is never mistaken for a result."""
    SYSTEM = "system"
    AI = "ai"                           # text or a proposal from a model
    TOOL = "tool"                       # something this program really did
    RESULT = "result"                   # outcome of a deterministic check
    PERSON = "person"                   # a decision by the user


class RunStep(BaseModel):
    key: str
    agent: str
    title: str
    writes: bool = False                # a writing step that may have started is never repeated automatically
    status: StepStatus = StepStatus.PENDING
    started_at: datetime | None = None
    finished_at: datetime | None = None
    detail: str = ""

    @property
    def interrupted_write(self) -> bool:
        """It may have changed something and did not finish: a person has to look before anything is repeated."""
        return self.writes and self.started_at is not None and self.status not in (StepStatus.DONE, StepStatus.SKIPPED)


class RunEvent(BaseModel):
    run_id: str
    at: datetime = Field(default_factory=utcnow)
    kind: EventKind
    agent: str = ""
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class Approval(BaseModel):
    by: str
    at: datetime = Field(default_factory=utcnow)
    what: str
    mode: ExecutionMode = ExecutionMode.INSPECT
    environment_id: str = ""
    project_id: str = ""
    case_ids: list[str] = Field(default_factory=list)
    scenario_ids: list[str] = Field(default_factory=list)      # workflow scenarios on temporary Work Items (mode B)
    fingerprint: str = ""               # hash of the approved checks and scenarios: a change needs a new approval


class ManualScenario(BaseModel):
    """A scenario worth testing that this program cannot check by itself."""
    requirement_id: str
    requirement_label: str = ""
    title: str
    polarity: str = "positive"
    steps: list[str] = Field(default_factory=list)
    expected: str = ""
    quote: str = ""
    grounded: bool = True


class RejectedProposal(BaseModel):
    requirement_label: str = ""
    title: str
    proposal: str = ""
    reason: str


class RequirementInsight(BaseModel):
    """What the model says a requirement means. Advice for the reader, never a result."""
    requirement_id: str
    requirement_label: str = ""
    understanding: str = ""
    polarion_objects: list[str] = Field(default_factory=list)
    expected_behaviour: list[str] = Field(default_factory=list)
    missing_criteria: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)


class AreaCoverage(BaseModel):
    area: str
    title: str
    status: str                         # complete | partial | unavailable | error
    found: int = 0
    providers: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)


class DiscoveryReport(BaseModel):
    """What the server and the project offer, as detected. Kept with the run: evidence for exactly this release."""
    release: str | None = None
    internal_version: str = ""
    build: str = ""
    confidence: float = 0.0
    signals: list[str] = Field(default_factory=list)
    adapter: str = ""
    api: str = ""                       # what the available endpoints are known from
    project_id: str = ""
    project_name: str = ""
    providers: dict[str, str] = Field(default_factory=dict)
    areas: list[AreaCoverage] = Field(default_factory=list)
    capabilities_usable: int = 0
    capabilities_total: int = 0
    unavailable: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    changes: list[str] = Field(default_factory=list)        # since the previous inspection of this project
    changes_since: str = ""


class CheckMethod(BaseModel):
    """How a check will be done on this server. A prediction before the run, never a result."""
    testability: Testability
    mechanism: str = ""
    detail: str = ""


class AreaComparison(BaseModel):
    """Results of the test engine for one configuration area, counted by status."""
    area: str
    requirement_results: dict[str, int] = Field(default_factory=dict)
    health_results: dict[str, int] = Field(default_factory=dict)
    differences: list[str] = Field(default_factory=list)


class RunTitle(BaseModel):
    """One line in the list of runs."""
    id: str
    created_at: datetime
    task: str
    environment_id: str = ""
    environment_name: str = ""
    project_id: str = ""


class AgentRun(BaseModel):
    id: str = Field(default_factory=_id)
    task: str
    mode: ExecutionMode = ExecutionMode.INSPECT
    environment_id: str = ""
    environment_name: str = ""
    project_id: str = ""
    release: str | None = None
    set_id: str = ""
    snapshot_id: int | None = None
    provider_id: str = ""               # empty: fixed rules only
    provider_name: str = ""
    model: str = ""
    status: RunStatus = RunStatus.CREATED
    error: str = ""
    steps: list[RunStep] = Field(default_factory=list)
    drafts: dict[str, dict] = Field(default_factory=dict)      # answers already paid for, so a resume does not ask again
    discovery: DiscoveryReport | None = None
    config_refs: dict[str, list[ConfigRef]] = Field(default_factory=dict)      # requirement id -> names it uses
    methods: dict[str, CheckMethod] = Field(default_factory=dict)              # check id -> how it is done on this server
    areas: list[AreaComparison] = Field(default_factory=list)
    untested: list[str] = Field(default_factory=list)          # requirements without a verdict
    insights: list[RequirementInsight] = Field(default_factory=list)
    manual: list[ManualScenario] = Field(default_factory=list)
    rejected: list[RejectedProposal] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    approvals: list[Approval] = Field(default_factory=list)
    ui_targets: list[UiTarget] = Field(default_factory=list)   # pages the browser agent opens after the approval
    ui: UiInspection | None = None
    scenarios: list[Scenario] = Field(default_factory=list)    # prepared in every mode, tried only in mode B
    log_folder: str = ""                # chosen by a person; empty: the logs of a Polarion on this computer, if there is one
    evidence: EvidenceReport | None = None
    defects: list[Defect] | None = None                        # None: not analysed (yet), or a run of an earlier version
    ai_summary: str = ""                # written by a model on request; advice, never part of a result
    include_health: bool = False
    test_run_id: str = ""
    verdict: str = ""                   # copied from the test run, never set by a model
    created_by: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    def step(self, key: str) -> RunStep | None:
        return next((s for s in self.steps if s.key == key), None)

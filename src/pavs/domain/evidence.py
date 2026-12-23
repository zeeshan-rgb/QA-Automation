"""What was found behind the results of a run: server log entries, missing evidence, defects. No verdict is made here."""
from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field

from .models import utcnow


class ScriptState(str, Enum):
    """How a script execution ended according to the log. None of these says that the script did its job."""
    ENDED = "ended"                     # status OK and no error printed
    ERRORS = "errors"                   # status OK, but the script itself printed an error
    NOT_OK = "not_ok"                   # any other end status: WITH_WARNING, FAILED, CANCELLED
    OPEN = "open"                       # the log holds no end


class Match(str, Enum):
    """Why an entry is taken to belong to a test, the surest reason first."""
    NAMED = "names the test Work Item"
    REQUEST = "same server request"
    TIME = "same account and time"      # something else this account did at that moment would look the same


class ScriptRun(BaseModel):
    script: str
    state: ScriptState
    status: str = ""                    # as Polarion wrote it
    at: datetime                        # in the clock of this computer when it is known, else as written in the log
    user: str = ""
    item: str = ""                      # the object Polarion names in the log context
    request: str = ""                   # Polarion's correlation id
    duration_ms: int | None = None
    returned: str = ""                  # what the script returned; a condition returns the reason of its refusal
    lines: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    file: str = ""
    line: int = 0
    tests: list[str] = Field(default_factory=list)              # check ids of the attempts it belongs to; empty: only to the run
    match: Match = Match.TIME

    @property
    def refusal(self) -> str:
        """The reason a condition gave for refusing an action. Conditions return true, or false, or such a text."""
        return "" if self.returned.lower() == "true" else "no reason given (it returned false)" if self.returned.lower() == "false" else self.returned

    @property
    def problem(self) -> str:
        """In words, or '' when the log shows none. A condition that prints the reason of its refusal as an error works as intended."""
        if self.state == ScriptState.OPEN:
            return "no end is recorded"
        if self.state == ScriptState.NOT_OK:
            return f"ended with status {self.status}" + (f": {self.errors[0]}" if self.errors else "")
        own = [e for e in self.errors if not (self.refusal and self.refusal in e)]
        return f"printed an error: {own[0]}" if own else ""


class LogProblem(BaseModel):
    """An ERROR entry of the server log."""
    at: datetime
    level: str
    source: str
    text: str
    user: str = ""
    request: str = ""
    file: str = ""
    line: int = 0
    tests: list[str] = Field(default_factory=list)
    match: Match = Match.TIME


class LogReading(BaseModel):
    folder: str = ""
    chosen_by_person: bool = False
    files: list[str] = Field(default_factory=list)
    clock: str = ""                     # how the times of the log were compared with the times of the run
    problem: str = ""                   # why nothing was read
    scripts: list[ScriptRun] = Field(default_factory=list)
    errors: list[LogProblem] = Field(default_factory=list)
    left_out: int = 0                   # entries of this run beyond the number that is kept
    unrelated: int = 0                  # scripts and errors at that time that belong to somebody else: counted, not kept


class EvidenceReport(BaseModel):
    collected_at: datetime = Field(default_factory=utcnow)
    log: LogReading = Field(default_factory=LogReading)
    gaps: list[str] = Field(default_factory=list)               # evidence that should be there and is not


class DefectKind(str, Enum):
    MISSING = "Missing in the configuration"
    WRONG = "Configuration differs from the requirement"
    INCONSISTENT = "Configuration is inconsistent"
    NOT_ENFORCED = "Configured, but not enforced by the server"
    BEHAVIOUR = "Server behaves differently from its configuration"
    SCRIPT = "Script problem"
    INTERFACE = "User interface"
    DATA = "Project data"
    TEST = "Problem of the test, not proven to be a defect"


class Basis(str, Enum):
    """How sure the cause is."""
    PROVEN = "proven"                   # read directly in the configuration or in the answer of the server
    LIKELY = "likely"                   # something was found that explains it
    OPEN = "open"                       # the symptom is known, the cause is not


class DefectAdvice(BaseModel):
    """What a model wrote about a defect. Advice, never a finding."""
    explanation: str = ""
    causes: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)


class Defect(BaseModel):
    id: str                             # D1, D2, ... in the order of the list
    kind: DefectKind
    severity: str                       # high | medium | low
    title: str
    cause: str
    basis: Basis
    from_log: bool = False              # the cause quotes the server log: such text is only given to a model when a person allows it
    results: list[str] = Field(default_factory=list)            # check ids
    requirements: list[str] = Field(default_factory=list)       # labels
    affected: list[str] = Field(default_factory=list)           # configuration elements, with the file where it is known
    evidence: list[str] = Field(default_factory=list)
    suggestion: str = ""
    risks: list[str] = Field(default_factory=list)              # what else uses the same thing and has to be tested again
    since: str = ""                     # it passed in this earlier run
    advice: DefectAdvice | None = None

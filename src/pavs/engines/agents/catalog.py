"""The agents of the workspace and what each one really is today. Shown as it is in the UI: nothing here is a promise."""
from __future__ import annotations

from dataclasses import dataclass

from ...domain.tasks import Permission as P


@dataclass(frozen=True)
class AgentInfo:
    key: str
    name: str
    purpose: str
    uses_ai: bool
    stage: int                          # stage of docs/AGENTIC-PLAN.md that builds it
    state: str                          # "ready" | "partly" | "planned"
    note: str = ""
    may: frozenset[P] = frozenset()     # the most a task of this agent can be allowed; enforced where the access happens
    minutes: int = 15                   # a reading task that takes longer is stopped
    retries: int = 0                    # again after a temporary problem; never for a task that may write
    asks: frozenset[str] = frozenset()  # offers it may request from the orchestrator


ORCHESTRATOR = "Orchestrator"
ANALYST = "Requirement Analyst"
DISCOVERY = "Polarion Discovery"
CONFIGURATION = "Configuration Validation"
EXECUTION = "Test Execution"
WORKFLOW = "Workflow Testing"
BROWSER = "Browser Automation"
EVIDENCE = "Evidence & Log Analysis"
DEFECTS = "Defect Analysis"
REPORTING = "Reporting"
STRATEGY = "Test Strategy"
SCRIPTS = "Script Analysis"
API = "API Testing"
REVIEWER = "QA Reviewer"
OFF_BY_DEFAULT = (STRATEGY, REVIEWER)          # use a model only after a person chose one for them

AGENTS = (
    AgentInfo("orchestrator", ORCHESTRATOR, "Runs the steps in order, waits for approval, resumes, keeps the history", False, 1, "ready"),
    AgentInfo("analyst", ANALYST, "Explains requirements and proposes checks; code validates every proposal", True, 1, "ready",
              may=frozenset({P.ASK_MODEL}), minutes=180, retries=1),
    AgentInfo("discovery", DISCOVERY, "Detects the release and what the server offers, reads the project configuration, names what could not be read", False, 2, "ready",
              may=frozenset({P.READ_CONFIG, P.READ_API}), minutes=60, retries=2),
    AgentInfo("configuration", CONFIGURATION, "Matches the requirements with the configuration, chooses the check method, groups the results by area", False, 2, "ready",
              may=frozenset({P.READ_CONFIG}), asks=frozenset({"second-reading"})),
    AgentInfo("scripts", SCRIPTS, "Reads scripts and templates of the project or of a folder: syntax, known mistakes, API methods the release does not have", False, 7, "ready",
              "it reads them and never runs one", may=frozenset({P.READ_CONFIG}), minutes=30, retries=2),
    AgentInfo("strategy", STRATEGY, "Rates the risk of each requirement and names what the plan does not test; a model may propose the missing checks", True, 7, "ready",
              "the rating uses fixed rules; the model is off until you choose one here", may=frozenset({P.ASK_MODEL}), minutes=60, retries=1, asks=frozenset({"match", "scenarios"})),
    AgentInfo("workflow", WORKFLOW, "Turns transitions, required fields, required links and permissions into scenarios: what must be refused and what must work", False, 4, "ready",
              "approvals, signatures and script conditions are named, not prepared", may=frozenset({P.READ_CONFIG})),
    AgentInfo("browser", BROWSER, "Opens the pages you name after you signed in yourself, reads links, '+' menus and fields, takes screenshots, changes nothing", False, 3, "ready",
              "page structure known from Polarion 2606", may=frozenset({P.BROWSER}), minutes=60),
    AgentInfo("api", API, "Tests the REST API by reading: sign-in, error answers, whose token it is, reading as a test account, actions the server offers; reads failed and doubtful checks a second time", False, 7, "ready",
              "it creates and changes nothing", may=frozenset({P.READ_API}), minutes=30, retries=2),
    AgentInfo("execution", EXECUTION, "Runs the approved checks with the deterministic test engine; in controlled mode also the scenarios, on temporary Work Items it deletes again", False, 4, "ready",
              "test data only through the REST API", may=frozenset({P.READ_CONFIG, P.READ_API, P.TEST_DATA}), minutes=180, retries=2),
    AgentInfo("evidence", EVIDENCE, "Finds the server log entries that belong to the run and names evidence that is missing; that a script ran is never called a success", False, 5, "ready",
              "log format known from Polarion 2606; the logs of another server have to be given as files", may=frozenset({P.READ_LOGS}), minutes=30),
    AgentInfo("reviewer", REVIEWER, "Checks the plan and the results with rules of its own: is there evidence, does it show the effect, do findings contradict each other. "
              "It can hold a conclusion back and never makes a PASS or FAIL; a model may ask questions about the plan", True, 7, "ready",
              "the review uses fixed rules; the model is off until you choose one here", may=frozenset({P.ASK_MODEL}), minutes=30, asks=frozenset({"second-reading"})),
    AgentInfo("defects", DEFECTS, "Turns failed checks into defects: cause as far as it is proven, affected configuration, suggested fix, regression risk; a model may explain them", True, 5, "ready",
              "it never repairs anything", may=frozenset({P.ASK_MODEL})),
    AgentInfo("reporting", REPORTING, "Writes everything about a run into one report: HTML, PDF, Excel or JSON", False, 5, "ready", "on request: Export report"),
)


RULES = "Fixed rules"
_BY_NAME = {a.name: a for a in AGENTS} | {RULES: AgentInfo("rules", RULES, "Generates tests from the words of a requirement", False, 1, "ready")}      # part of the test engine, not an agent


def by_name(name: str) -> AgentInfo | None:
    return _BY_NAME.get(name)

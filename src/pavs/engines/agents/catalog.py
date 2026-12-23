"""The agents of the workspace and what each one really is today. Shown as it is in the UI: nothing here is a promise."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AgentInfo:
    key: str
    name: str
    purpose: str
    uses_ai: bool
    stage: int                          # stage of docs/AGENTIC-PLAN.md that builds it
    state: str                          # "ready" | "partly" | "planned"
    note: str = ""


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

AGENTS = (
    AgentInfo("orchestrator", ORCHESTRATOR, "Runs the steps in order, waits for approval, resumes, keeps the history", False, 1, "ready"),
    AgentInfo("analyst", ANALYST, "Explains requirements and proposes checks; code validates every proposal", True, 1, "ready"),
    AgentInfo("discovery", DISCOVERY, "Detects the release and what the server offers, reads the project configuration, names what could not be read", False, 2, "ready"),
    AgentInfo("configuration", CONFIGURATION, "Matches the requirements with the configuration, chooses the check method, groups the results by area", False, 2, "ready"),
    AgentInfo("workflow", WORKFLOW, "Turns transitions, required fields, required links and permissions into scenarios: what must be refused and what must work", False, 4, "ready",
              "approvals, signatures and script conditions are named, not prepared"),
    AgentInfo("browser", BROWSER, "Opens the pages you name after you signed in yourself, reads links, '+' menus and fields, takes screenshots, changes nothing", False, 3, "ready",
              "page structure known from Polarion 2606"),
    AgentInfo("execution", EXECUTION, "Runs the approved checks with the deterministic test engine; in controlled mode also the scenarios, on temporary Work Items it deletes again", False, 4, "ready",
              "test data only through the REST API"),
    AgentInfo("evidence", EVIDENCE, "Finds the server log entries that belong to the run and names evidence that is missing; that a script ran is never called a success", False, 5, "ready",
              "log format known from Polarion 2606; the logs of another server have to be given as files"),
    AgentInfo("defects", DEFECTS, "Turns failed checks into defects: cause as far as it is proven, affected configuration, suggested fix, regression risk; a model may explain them", True, 5, "ready",
              "it never repairs anything"),
    AgentInfo("reporting", REPORTING, "Writes everything about a run into one report: HTML, PDF, Excel or JSON", False, 5, "ready", "on request: Export report"),
)

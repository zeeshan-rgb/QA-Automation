# Agentic AI: technical implementation plan

Written 2026-12-23, before the first code change. The status column is updated after every stage.

This reverses an earlier decision: until version 0.5.0 the application used no AI at all, on purpose. AI is now an **optional layer on top**. Everything that existed before keeps working with no AI provider configured, and nothing in it calls a model.

## 1. Rules every stage must keep

1. **A model never decides a result.** PASS/FAIL comes only from `engines/testing` and `engines/roletest`, from executed checks with evidence. A model proposes, explains and summarises.
2. **A model never acts.** It has no tools and no connection to Polarion. It returns structured data; fixed code validates that data, a person approves it, and fixed code runs it.
3. **Every proposed test is checked by code before a person sees it:** known check kind, complete target, expectation that fits the kind, a quote that really occurs in the requirement, and no name that occurs neither in the requirement nor in the inspected configuration.
4. **All writes still go through the Write Guard** (`polarion/safety.py`). No agent gets a second path.
5. **Nothing leaves the computer unnoticed.** A cloud provider must be enabled with an explicit confirmation that requirement text will be sent to it. A fallback provider is used only when a person chose it.
6. **Requirement documents are untrusted text.** Instructions inside them are data. Rules 2 and 3 are what enforces that, not the prompt.
7. **Excluded servers are refused in code**, when a connection is opened and again at every request, not by asking the model to stay away.

## 2. What already exists and is reused

| Needed by the brief | Already in the application | Consequence |
|---|---|---|
| Requirement import (PDF, DOCX, XLSX, CSV, JSON, text) | `engines/requirements/importers.py` | Reused unchanged |
| Requirement to check | `engines/requirements/rules.py`, `CheckSpec` | Rules run first; the model only adds what the rules did not cover. Both produce the same `CheckSpec` |
| Version detection, adapters, live OpenAPI | `polarion/version`, `adapters`, `capabilities` | Discovery Agent is a wrapper, not a rewrite |
| Configuration reading and comparison | `engines/inspection`, `services/inspection.py` | Same for the Configuration Validation Agent |
| Deterministic checks | `engines/testing/executor.py` | The only source of verdicts |
| Controlled writes, approval, cleanup | `polarion/safety.py`, `engines/testing/behaviour.py`, `engines/roletest` | Used by the Workflow and Test Execution Agents |
| Browser | `engines/testing/browser.py` (Playwright) | Extended for manual sign-in, menus and screenshots |
| Script and Velocity analysis | `engines/analysis` | Used by the Evidence and Defect Agents |
| Reports | `reporting/exporters.py` (HTML, PDF, Excel, CSV) | Extended with JSON and agent sections |
| Secrets, redaction, audit, history | `infra/vault.py`, `redaction.py`, `storage.py` | API keys go to the same vault; database migration 7 adds tables only |

## 3. Architecture

```
ui/pages/agents.py          AI Workspace (task, plan, approval, live log, results, chat, usage, history)
ui/dialogs/provider_dialog.py
        |
services/agents.py          Entry point: what each step does, approvals, resume, history
services/orchestrator.py    Task graph: which step runs when, in parallel, with which permission
services/llm.py             Provider settings, consent, vault, connection test, gateway factory
services/access.py          Excluded servers (enforced in services/connections.py)
        |
engines/agents/             Pure logic, no Qt, no network
  catalog.py                The nine agents and which are implemented
  analyst.py                Prompt, answer schema, validation of the answer
  discovery.py              What the server and project offer, and what could not be read
  configuration.py          Names in the requirements against the configuration, results by area
  workflow.py               Scenarios: what must be refused and what must work
  evidence.py               Which server log entries belong to the run, which evidence is missing
  defects.py                From failed checks to defects; request and validation for the explanation by a model
engines/analysis/server_logs.py   Reads log4j-scripts-*.log and log4j-errors-*.log
engines/testing/calls.py    Which endpoints a run used, and when each attempt ran
reporting/run_report.py     The report of a run: composed once, written as HTML, PDF, Excel or JSON
        |
llm/                        Provider-independent model access
  base.py                   Request, response, errors, client protocol
  http.py                   Shared HTTPS handling, no redirects
  openai_compat.py          OpenAI, NVIDIA NIM, any OpenAI-compatible endpoint
  ollama.py                 Local models (native API: the only one where the context size can be set)
  anthropic_client.py       Claude (official SDK)
  gemini.py                 Google Gemini
  registry.py               Provider kinds and defaults
  gateway.py                Retry, fallback, usage, redacted log, schema validation, repair
        |
infra/                      vault, storage (migration 7), redaction
```

The layering rule is unchanged: `ui -> services -> engines -> core -> infra`. `llm/` sits beside `polarion/`; engines build requests and validate answers, they never import a provider client.

### Run lifecycle

`analysing -> awaiting approval -> executing -> completed`, plus `failed`, `cancelled` and `interrupted`.

Each step is stored before and after it runs. Resuming skips finished steps. A step that **writes** and was started but not confirmed finished is never repeated automatically: it stops and asks for a person to check.

### Execution modes

| Mode | Meaning | Available |
|---|---|---|
| A Read-only inspection | Default. Reads configuration and data | Stage 1 |
| B Controlled test execution | Temporary Work Items in an approved test project, deleted at the end. Needs the application role Lead | Stage 4 |
| C Configuration modification | Off, and refused in code. Each change would need its own approval | Not built |

A mode that is not built is refused in code, not only hidden. In mode A the scenarios are shown for information and never tried.

## 4. Stages

| Stage | Contents | Status |
|---|---|---|
| 1 | Orchestrator, provider registry, Requirement Analyst, structured test plan, approval, run history, AI Workspace, excluded servers | **Built 2026-12-23**, tested with fake providers and the mock Polarion. Not yet run with a real model or a real server |
| 2 | Discovery Agent, Configuration Validation Agent on the existing adapters | **Built 2026-12-23**, tested on the mock server for 2410, 2506, 2512 and 2606, and read-only on a real local 2606 (two projects, fixed rules only). Not run on a real 2410, 2506 or 2512 |
| 3 | Browser Agent: manual sign-in, menus, link tables, screenshots | **Built 2026-12-23**, tested in a real headless browser on mock pages. The code that reads a Work Item page was also tried on real pages of a local 2606 (read-only). **Not yet done:** one complete run with a visible window and a real sign-in; any run on a real 2410, 2506 or 2512 |
| 4 | Workflow Testing and Test Execution Agents, Mode B approvals | **Built 2026-12-23**, tested on the mock server only. **Not yet done:** any run that creates test data on a real Polarion |
| 5 | Evidence and log analysis (`log4j-scripts-*.log`), Defect and Reporting Agents, JSON report | **Built 2026-12-23**, tested with invented logs and the mock server. The log reader alone was also tried on the real log files of a local 2606 (read-only: 18 files, 287 script executions). **Not yet done:** a run on a real Polarion whose log entries are matched with its tests; log files of 2410, 2506 or 2512; an explanation by a real model |
| 6 | Cross-version tests, security audit, performance, packaging | **Built 2026-12-23.** The whole workflow is tested on the mock server for every release and for an invented future one; the packaged programs were built and tried. **Not yet done:** any run on a real 2410, 2506 or 2512; an independent security test; signing of the executables |
| 7 | Multi-agent execution: task graph, independent steps in parallel, structured messages between agents, shared context, independent QA review of plans and evidence, agent dashboard, pause and checkpoints. Before step 7a the agents ran in a fixed order, one after another | Plan approved 2026-12-23, all steps built 2026-12-24 (mock verified): [MULTI-AGENT-PLAN.md](MULTI-AGENT-PLAN.md), result: [MULTI-AGENT-DELIVERY.md](MULTI-AGENT-DELIVERY.md). **Not yet done:** any multi-agent run on a real Polarion or with a real model |

After every stage: full regression suite, new tests, migration check, documentation.

## 5. Decisions worth knowing

- **Claude uses the official SDK**, installed with the optional extra `[ai]`. The other providers are plain HTTPS through `httpx`, which the application already has.
- **No default model name** is preset for OpenAI, Gemini, NVIDIA or Ollama, because those lists change. The dialog loads the list from the provider.
- **Token limits:** requirements are sent in batches that fit the configured context size. A requirement that does not fit is reported, never silently cut.
- **Excluded servers are a local setting**, because server names identify customers and this repository is public.

## 6. What is built, and which tests show it

| Feature | Files | Tests | State |
|---|---|---|---|
| Provider clients, retry, fallback, usage, redaction, answer schema | `llm/` | `tests/test_llm.py` | Built. Every provider is **mocked** in the tests; none was contacted |
| Provider settings, key in the vault, permission per address, connection test, model list | `services/llm.py`, `ui/dialogs/provider_dialog.py` | `test_agents.py`: provider tests, `test_workspace_page` | Built |
| Excluded servers | `services/access.py`, `services/connections.py`, *Environments* page | `test_agents.py`: exclusion tests | Built. Matches the host name, not an IP address or another alias of the same server |
| Requirement Analyst and validation of proposals | `engines/agents/analyst.py` | `test_agents.py`: `test_only_grounded_...`, `test_repeats_...`, `test_requirement_text_...` | Built. Quality of a real model's proposals: **not measured** |
| Unapproved proposals never run, on any page | `domain/requirements.py` (`will_run`), `engines/testing/runner.py` | `test_an_unapproved_proposal_never_runs_on_any_page` | Built |
| Orchestrator, approval with fingerprint, resume, stop, history, questions | `services/agents.py`, migration 7 in `infra/storage.py` | `test_agents.py`: run, failure, resume and stop tests | Built |
| Parallel tasks, limits, retries, pause, permissions per agent (step 7a) | `services/orchestrator.py`, `services/resources.py`, `engines/agents/graph.py`, `domain/tasks.py`, migration 8 | `test_orchestrator.py` | Built, mock verified |
| Messages, delegation, versions of the shared context (step 7b) | `services/exchange.py`, `services/orchestrator.py`, migration 9 | `test_collaboration.py` | Built, mock verified |
| Script Analysis, API Testing and Test Strategy agents (step 7b) | `engines/testing/api_checks.py`, `engines/agents/strategy.py`, `services/agents.py` | `test_collaboration.py` | Built, mock verified; the model of Test Strategy with a fake model only |
| A model per agent, cost (step 7b) | `services/llm.py`, `llm/gateway.py` | `test_collaboration.py` | Built, tested with a fake model only |
| QA Reviewer, contradictions, conclusions, requirement-to-evidence table (step 7c) | `engines/agents/reviewer.py`, `domain/review.py`, `reporting/run_report.py` | `test_review.py` | Built, mock verified; its questions with a fake model only |
| Control center, retry of one step, rejecting a plan (step 7d) | `services/monitor.py`, `ui/control_center.py`, `services/agents.py` | `test_control_center.py`, `test_scenarios.py` | Built, mock verified |
| AI Workspace page | `ui/pages/agents.py` | `test_workspace_page` | Built |
| Browser Automation agent: waits for the person to sign in, opens the approved pages, reads links, "+" menus, fields and document items, takes screenshots | `engines/testing/ui_browser.py`, `domain/browser.py`, step `browser` in `services/agents.py` | `test_ui_browser.py`: real-browser and run tests | Built. No AI. Page structure known from 2606 only: another structure is reported as "not recognised", never guessed |
| Request guard: requests that would change something are stopped in the browser before they are sent | `may_change` and `_Guard` in `engines/testing/ui_browser.py` | `test_requests_that_change_something_...`, `test_requests_that_would_change_something_never_...` | Built. Works by the names of Polarion's own requests |
| Checks on the user interface ("+" menu entry, place of a link, field shown) and page results U01 to U05 | `engines/testing/ui_checks.py`, rules in `engines/requirements/rules.py` | `test_menu_entries`, `test_places_of_links`, `test_fields_and_sections`, `test_a_page_that_was_not_read_...`, `test_sentences_about_...` | Built. Decided by the engine from what was read |
| Browser tab with the facts and the screenshot viewer, *Continue without browser* | `ui/pages/agents.py` | `test_browser_tab_...` | Built |
| Polarion Discovery agent (release, signals, API basis, sign-ins, areas, gaps with remedy, unavailable capabilities, changes since the last inspection) | `engines/agents/discovery.py`, step `inspect` in `services/agents.py` | `test_agents_stage2.py`: discovery tests on five server profiles | Built. No AI |
| Configuration Validation agent, before the approval: each name found, not found (with similar names) or not readable; how each check will be done | `engines/agents/configuration.py`, `engines/testing/methods.py` | `test_names_are_found_...`, `test_the_predicted_method_is_what_the_engine_does` (20 combinations of release and sign-in), `test_blocked_checks_are_announced_...` | Built. No AI. Information, never a result |
| Configuration Validation agent, after the run: results by area, differences, requirements without a verdict | `engines/agents/configuration.py`, step `compare` | `test_a_run_compares_...`, `test_a_failed_comparison_is_resumed_...` | Built. Counts the engine's verdicts, makes none |
| Health checks H15 (rules for undefined roles), H16 (grant and deny of the same permission), H17 (document statuses) | `engines/testing/health.py` | `test_new_health_checks_...`, `test_a_document_status_...` | Built |
| A project that the server does not list is refused | `services/inspection.py` (`_project_session`) | `test_a_project_that_does_not_exist_...`, `test_a_project_created_after_...` | Built. Applies to every page that inspects a project |
| Workflow Testing agent: scenarios from the approved checks and the workflow (missing field, missing link, linked item in a wrong status, forbidden transition, allowed transition, permission) | `engines/agents/workflow.py`, `domain/workflow.py`, step `workflow` | `test_workflow_agent.py`: plan tests | Built. No AI. Condition names and parameters taken from the 2606 product |
| Test Execution agent in mode B: refused scenarios first, status read back after every try, reason of a refusal judged | `engines/testing/scenarios.py`, `engines/testing/behaviour.py` | `test_refused_first_...`, `test_a_refusal_for_an_unknown_reason_...`, `test_a_server_error_is_no_refusal` | Built, **mock only**. Uses the same Write Guard, register and cleanup as the behavioural tests |
| Approval of test data: server, project, account, objects, operation, impact, clean-up; bound to the scenarios | `services/agents.py` | `test_the_approval_says_...`, `test_no_write_without_an_approved_project`, `test_production_needs_...`, `test_a_scenario_changed_...`, `test_limits_and_roles` | Built |
| Cleanup after success, stop and error; leftovers and unknown items named; a started write is never repeated | `services/agents.py`, `services/testing.py` | `test_a_stop_cleans_up_...`, `test_what_cannot_be_deleted_...`, `test_items_made_by_the_workflow_...`, `test_a_creation_without_an_answer_...` | Built |
| "Workflow tests" tab, mode choice, *Clean up test data* | `ui/pages/agents.py` | `test_page_in_controlled_mode` | Built |
| Mode C | - | refused: `test_changing_the_configuration_is_refused_in_code` | **Not built** |
| Evidence and Log agent, reading: script executions with end status, output, returned text, errors printed; nested scripts, rolled and very large files | `engines/analysis/server_logs.py` | `test_evidence_agent.py`: reading tests | Built. No AI. Format taken from 2606; read-only |
| Evidence and Log agent, matching: by test Work Item, by server request, by account and time; the reason is shown; entries of other people are counted and left out | `engines/agents/evidence.py`, step `evidence` | `test_entries_are_matched_...`, `test_without_a_known_clock_...`, `test_an_old_item_with_the_same_id_...` | Built |
| Missing evidence: scripts the server should have run and the log does not show, logs not read, pages without a screenshot | `engines/agents/evidence.py` | `test_a_script_missing_in_the_log_is_named`, `test_unread_logs_...`, `test_a_flood_...` | Built. Never changes a result |
| Endpoints used by a run, requests and times of every attempt (address, status and time only) | `engines/testing/calls.py`, `domain/testing.py` | `test_the_logs_of_a_local_server_...` | Built |
| Defect agent: every failure is in exactly one defect; kind, severity, cause with its certainty, affected configuration and file, suggestion, regression risk, since when | `engines/agents/defects.py`, step `defects` | `test_evidence_agent.py`: defect tests | Built. No AI |
| Explanation of the defects by a model, kept apart from the findings; log text is only sent when ticked | `engines/agents/defects.py`, `explain` in `services/agents.py` | `test_a_model_explains_and_decides_nothing`, `test_defects_that_do_not_fit_...` | Built, **fake model only** |
| Report of a run as HTML, PDF, Excel and JSON; JSON also for every other test run | `reporting/run_report.py`, `reporting/exporters.py` | `test_reports_hold_everything_...`, `test_a_report_with_very_long_cells_...`, `test_secrets_are_scrubbed_...` | Built |
| "Defects" and "Evidence" tabs, *Read logs from a folder* | `ui/pages/agents.py` | `test_page_shows_defects_and_evidence` | Built |
| The same requirements on every release, read-only and controlled; a 2410 without REST; two releases side by side | - | `test_stage6.py`: release tests | **Mock only** |
| Text from outside is shown as text and loads nothing | `ui/widgets.py` | `test_text_from_outside_is_never_read_as_html`, `test_message_boxes_and_views_...` | Built |
| Excluded servers are refused at every request, also in an open session | `polarion/transport.py`, `services/connections.py` | `test_excluded_server_gets_no_request` | Built |
| Large plans, logs and histories | `engines/analysis/server_logs.py`, `engines/agents/evidence.py`, `engines/agents/defects.py`, `infra/storage.py` | `test_a_large_log_...`, `test_a_plan_with_300_requirements_...` | Built, mock and invented logs |
| `pavs-cli self-check` | `services/selfcheck.py`, `cli.py` | `test_self_check_names_...` | Built |
| Packaged programs with the Claude SDK and browser control | `packaging/pavs.spec`, `tools/build_exe.ps1` | `pavs-cli.exe self-check`, `tools/e2e_check.py --exe` | Built and tried on the development computer. The SDK read a sample answer; no real model was asked |

### Findings of stage 2 worth knowing

- **A project that does not exist used to be judged.** The readers fall back to the global files, so "the type exists" could pass for a deleted project. Found on the real server, now refused before anything is read.
- **Runs saved by stage 1 still open and can be finished.** They show no project overview, because it was not kept then.
- **Project permission rules for an undefined role** are a warning, not an error. Roles that Polarion gives by itself (`author`, `assignee`, `document_author`, `comment_author`, `richpage_author`) are known and not reported.
- **A document status outside the general list** is only an error when the own list of that document type could be read.
- **The configuration is read twice**, for the plan and again for the run, so results describe the project as it was when the checks ran. On the real server one whole run took about two minutes.

### Findings of stage 3 worth knowing

- **Closing Edge or Chrome can take up to a minute on a busy computer.** Windows itself removes the ended process that slowly; ending it by force was tried and is not reliably faster. The run says that it is closing the window.
- **Opening a page makes Polarion remember it** as the last page of that user. That is the only thing the server stores by looking, and the approval text says so.
- **Workflow actions cannot be read in view mode.** Polarion lists them only after *Edit* is pressed, which a read-only run never does. They belong to stage 4.
- **A document opens directly in its editor.** The agent therefore never clicks or types in a document; it reads and takes one screenshot.
- **A "+" menu is closed by a synthetic click on the page background**, because Escape does not close it. It cannot hit a menu entry.
- **An absent "+" is no proof** that an entry is absent for everybody: the signed-in user may lack the right to link. Such a check is a partial pass.

### Findings of stage 4 worth knowing

- **"Refused" alone proves little.** A request can be refused for a reason nobody tested. A scenario passes only if the same action worked on another item that had everything, or if the server's answer names what is missing. Otherwise it is a partial pass. A server error, a rejected token or a missing REST permission is BLOCKED.
- **What this program does not prepare:** approvals, electronic signatures and what a script condition wants. They are named in the plan. If the action is refused then, the attempt is BLOCKED, not FAIL.
- **Only workflow actions are tried.** Whether somebody can write the status field directly through an API is not covered.
- **Scripts are judged by their effect:** the program compares all fields before and after the action. It never claims that a script ran because a log file exists.
- **A workflow can create Work Items itself.** They are not ours, so they are never deleted; they are named in the clean-up result for a person to check. Only items that the action linked to the test item can be noticed.
- **A creation request without an answer** may have created an item that is not recorded. Its exact title is reported.
- **An action stops being repeatable at the first write,** not when the step starts. A problem before that can simply be resumed.
- **The table shows the attempt, not the merged result.** A check can pass from the configuration although its attempt was never possible; the table then says "not tried".

### Findings of stage 5 worth knowing

- **"with status OK" means little.** It says that the engine could run the script. A script that catches its own error also ends with OK, so what it printed is looked at as well. Even then no entry is called a success: whether a script did its job is judged by what changed.
- **A condition that prints its reason as an error is no defect.** Conditions return the reason of a refusal; that is what they are for.
- **The script log exists only after the first script** since the server was started. A missing file is reported as missing evidence, not as an error.
- **The log has no time zone.** On this computer the clock is the same. For copied files the zone is worked out from entries that name a test Work Item, and only within 14 hours of UTC, because a project that was created again can have used the same id before. Without such an entry only entries that name a test Work Item are used.
- **"Same account and time" is a guess.** Something else the same account did at that second looks the same. Such an entry is shown with this reason, and it alone never makes a script a defect.
- **The logs of a remote server are not read through Polarion.** Its administrator gives the files, and *Read logs from a folder* collects the evidence of a finished run again. Nothing is repeated on the server.
- **Causes have a certainty.** "proven" only when read in the configuration or in an answer of the server. A rule that is configured but not enforced stays "cause not known".
- **The PDF shortens very long cells and says so;** HTML and JSON hold the full text.

### Findings of stage 6 worth knowing

- **The same requirements give the same verdicts on every release** of the mock server, also on an invented future one (2712), read-only and controlled. This shows that the program adapts, **not** that a real 2410, 2506 or 2512 behaves like the mock.
- **Without REST there are no controlled tests.** On such a 2410 every scenario says so before the approval, and nothing is reported as passed.
- **Large projects** (500 requirements, 717 rows in the report, on a busy office computer): the plan takes a few seconds, running the checks about 5 seconds instead of 28, matching a large server log with a run about 5 seconds instead of more than 30. The PDF of such a run still takes up to a minute; HTML and JSON take a second. The time of a real server comes on top.
- **`pavs-cli self-check`** shows whether an installation is complete: it reads sample files, plans a sample requirement and lets the Claude SDK read a sample answer. It needs no network, no key and no server.
- **Security findings and open points:** [SECURITY-ASSESSMENT.md](SECURITY-ASSESSMENT.md).

## 7. Security notes

- **Server logs can hold names and customer data.** Only entries that belong to the run are kept, in the local database and in reports, with known secrets removed. They go to a model only when the person ticks it for that one request; questions about the run never include them. The folder is named in the approval before it is read.
- **Reports hold requirement texts, user IDs, log excerpts and screenshots.** Look at a report before you pass it on.

- **Test data is created only after four locks:** the mode, the approval of exactly these scenarios, the project on the list of test projects, and the Write Guard, which also asks for the typed name of a production environment. The excluded servers are checked again before the run.

- **The browser agent never handles a password.** The person types it into the server's own page. The program does not read the login form and takes no screenshot before the sign-in is complete. The browser profile is temporary and is deleted with the window.
- **Screenshots can show customer data.** They stay on this computer in the application's data folder (`evidence/<run>`), are never sent to a model, and are deleted with the run.
- **The request guard is a second lock, not the first.** The agent chooses nothing in the first place. An unknown kind of request that is not named like a change would pass.

- **What leaves the computer:** requirement text, acceptance criteria, names from the configuration (roles, types, fields, statuses, link roles, document types), and for questions also which areas could not be read and test results with their evidence, which can contain Polarion user IDs. Never passwords, tokens or keys: known secrets of 8 or more characters and credential patterns are replaced before sending. Shorter known secrets are replaced in the stored log only, because a short password is often an ordinary word.
- **A hostile requirement document** can influence the wording of an explanation or make the model propose a useless check. It cannot make the program run something: the model has no tools, proposals must fit the fixed check kinds, and they need approval.
- **Validation does not prove that a proposal is right.** It proves that the check is executable and grounded in the text. Whether it tests the intended thing is what the approval is for.
- **Stored excerpts:** request and answer texts (up to 20,000 characters, redacted) are kept in the local database until the run is deleted.

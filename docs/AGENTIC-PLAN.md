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
7. **Excluded servers are refused in code**, at the one place that opens connections, not by asking the model to stay away.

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
services/agents.py          Orchestrator: stages, steps, approvals, resume, history
services/llm.py             Provider settings, consent, vault, connection test, gateway factory
services/access.py          Excluded servers (enforced in services/connections.py)
        |
engines/agents/             Pure logic, no Qt, no network
  catalog.py                The nine agents and which are implemented
  analyst.py                Prompt, answer schema, validation of the answer
  discovery.py              What the server and project offer, and what could not be read
  configuration.py          Names in the requirements against the configuration, results by area
  workflow.py               Scenarios: what must be refused and what must work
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
| 4 | Workflow Testing and Test Execution Agents, Mode B approvals | **Built 2026-12-23**, tested on the mock server only. **Not yet done:** any run that creates test data on a real Polarion. Script log files are not read yet (stage 5) |
| 5 | Evidence and log analysis (`log4j-scripts-*.log`), Defect and Reporting Agents, JSON report | Not started |
| 6 | Cross-version tests, security audit, performance, packaging | Not started |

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
| Evidence and log, Defect and Reporting agents | - | - | **Not built** (stage 5) |
| Packaged `.exe` with the Claude SDK | `packaging/pavs.spec` | - | **Not verified** (stage 6) |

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

## 7. Security notes

- **Test data is created only after four locks:** the mode, the approval of exactly these scenarios, the project on the list of test projects, and the Write Guard, which also asks for the typed name of a production environment. The excluded servers are checked again before the run.

- **The browser agent never handles a password.** The person types it into the server's own page. The program does not read the login form and takes no screenshot before the sign-in is complete. The browser profile is temporary and is deleted with the window.
- **Screenshots can show customer data.** They stay on this computer in the application's data folder (`evidence/<run>`), are never sent to a model, and are deleted with the run.
- **The request guard is a second lock, not the first.** The agent chooses nothing in the first place. An unknown kind of request that is not named like a change would pass.

- **What leaves the computer:** requirement text, acceptance criteria, names from the configuration (roles, types, fields, statuses, link roles, document types), and for questions also which areas could not be read and test results with their evidence, which can contain Polarion user IDs. Never passwords, tokens or keys: known secrets of 8 or more characters and credential patterns are replaced before sending. Shorter known secrets are replaced in the stored log only, because a short password is often an ordinary word.
- **A hostile requirement document** can influence the wording of an explanation or make the model propose a useless check. It cannot make the program run something: the model has no tools, proposals must fit the fixed check kinds, and they need approval.
- **Validation does not prove that a proposal is right.** It proves that the check is executable and grounded in the text. Whether it tests the intended thing is what the approval is for.
- **Stored excerpts:** request and answer texts (up to 20,000 characters, redacted) are kept in the local database until the run is deleted.

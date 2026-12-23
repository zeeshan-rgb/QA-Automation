# Multi-agent phase: delivery document

Written 2026-12-24, after step 7d. The plan and the notes on each step are in [MULTI-AGENT-PLAN.md](MULTI-AGENT-PLAN.md).

**In one paragraph:** the agents are now planned, started, watched and stopped by a real orchestrator. Independent steps run at the same time, agents exchange stored messages and get work done by others only through the orchestrator, a reviewer checks the plan and the results, and the control center shows what is in the database. All 14 required scenarios are demonstrated by automated tests **on the mock server**. **Nothing of this phase has run on a real Polarion or with a real AI model yet**, so the phase is not finished in the sense of the assignment until the real run in section 12 has been done.

How features are classified here:

| Word | Meaning |
|---|---|
| IMPLEMENTED AND TESTED | Tested, and the outcome does not depend on how a real Polarion or a real model behaves |
| MOCK VERIFIED | Works against the mock server or a fake model. A real one was not tried |
| IMPLEMENTED BUT NOT FULLY TESTED | A named part of it was never tried |
| NOT IMPLEMENTED | Does not exist |
| BLOCKED | Needs something this project does not have |

## 1. What existed before

Nine agents did real work, but one after another in one thread. There was no task graph, no parallel work, no message between agents, no pause and no independent review. A failure ended the run. Section 1 of the [plan](MULTI-AGENT-PLAN.md) has the full list, including two faults that had to be repaired first: the evidence of one task could contain requests of another one, and a new sign-in closed a connection that was in use.

## 2. Architecture before and after

```text
Before   page -> AgentService: step 1 -> step 2 -> ... -> step 10        (one thread, one shared object)

After    page (control center)  <-  Watch: read from the database
           |
         AgentService: describes the tasks of a run, keeps the approval
           |
         Orchestrator: task graph, limits, retry, pause, messages, delegation, versions of the context
           |            |            |
         task         task         task       each on its own copy, with the permissions of its agent
           |            |            |
         test engine, readers, reviewer, AI providers    (as before, plus reviewer, API checks, strategy)
           |
         Write Guard, role check, excluded servers       (as before; every request passes here)
```

Not changed: the test engine still makes every PASS and FAIL, all pages and exports of before exist, saved runs of earlier versions open, and everything works without an AI provider.

## 3. New modules and files

| File | What it does |
|---|---|
| `domain/tasks.py` | Permissions of an agent, attempts, messages, versions of the context |
| `domain/review.py` | Conclusions and the only function that makes one |
| `engines/agents/graph.py` | Tasks, dependencies, check for circles |
| `engines/agents/reviewer.py` | Rules of the QA Reviewer |
| `engines/agents/strategy.py` | Risk and gaps of a plan |
| `engines/testing/api_checks.py` | Checks of the REST API, second readings |
| `services/orchestrator.py`, `services/resources.py` | Scheduler; exclusive use of a project |
| `services/exchange.py` | Messages and shared context |
| `services/monitor.py` | What the control center shows, put together from the stored records |
| `ui/control_center.py` | Agents, task graph, timeline, details, retry |
| Migrations 8 and 9 | Tables `agent_tasks`, `agent_messages`, `agent_context`. Older tables are not changed |

Extended: `services/agents.py`, `engines/agents/catalog.py`, `reporting/run_report.py`, `ui/pages/agents.py`, `services/llm.py`.

## 4. Agents

| Agent | Responsibility | May | AI |
|---|---|---|---|
| Orchestrator | Starts, limits, repeats and stops the tasks | give work to agents | no |
| Requirement Analyst | Explains requirements, proposes checks | ask a model | optional |
| Polarion Discovery | Release, interfaces, configuration | read | no |
| Fixed rules | Tests from the wording of a requirement | - | no |
| Script Analysis | Reads scripts and templates, runs none | read | no |
| Configuration Validation | Finds the names in the project; compares afterwards | read | no |
| Workflow Testing | Prepares the workflow scenarios | read | no |
| Test Strategy | Risk, gaps | ask a model | off until chosen |
| Browser Automation | Reads pages in a window where you sign in | open the browser | no |
| API Testing | Tests the REST API by reading; second readings | read | no |
| Test Execution | Runs the approved checks. **The only one that can create test data** | read, write after your approval | no |
| Evidence & Log Analysis | Finds the log entries of the run | read server logs | no |
| QA Reviewer | Questions plan and results; can hold a conclusion back | ask a model | off until chosen |
| Defect Analysis | Turns failures into defects | ask a model | explanation on request |
| Reporting | Writes the report | - | no |

The tab *Agents* shows the exact permissions of each one, read from the program.

## 5. Orchestrator and communication

- A task names what it needs, what it reads and what it gives. Reading anything else is an error in the program.
- Messages have a type, sender, receiver, task, time, priority, evidence, data and status, and are stored with the run (at most 500).
- An agent never calls another one. It asks the orchestrator, which looks at the permissions of the agent that would do the work, and allows at most 3 levels and 20 requested tasks, no repetition and no circle. Requested work can never create test data, open the browser or read server logs.
- What agents share has versions. If a basis changes, a reading step is repeated; a writing step is only marked.
- Passwords and tokens are never in a message, in the context or in a report. Agents work with a connection, not with its credentials.

## 6. Parallel execution

Threads, normally at most 3 tasks at once (1 to 6). These can overlap: *configuration* and *workflow*; *scripts* beside the rules and the analyst; *API tests* beside the browser; *comparison* and *evidence*. Creating test data has the project for itself. Every task has a time limit; reading tasks are repeated after a temporary error, writing ones never.

A failure blocks only what depends on it. The failed step can then be tried again alone (**Try again** in the control center). A step that may have changed something in Polarion is never repeated, by nobody.

## 7. AI providers

| Provider | State |
|---|---|
| Claude, OpenAI, Gemini, NVIDIA NIM, Ollama, OpenAI-compatible | MOCK VERIFIED. No real model was asked so far |
| Another provider for each agent, fallback, tokens, cost from prices you enter | MOCK VERIFIED |
| Quality of the proposals of a real model | BLOCKED: needs a provider and its key |

## 8. Changes on the page

The *AI Workspace* page has a new tab **Control center**:

- **Agents:** every agent with its state, current task, finished steps, time worked, model and last activity.
- **Task graph:** what waits for what, before and after your approval.
- **Timeline:** when each agent really worked, what overlapped, and the history from planning to the report.
- **Details** of the selected agent: objective, work, input, output, tools used, evidence, attempts and errors, activity.
- **Try again** for a failed step, with the reason when that is not possible.

Also new: **Reject plan...** beside *Approve and run...*. While a run works, the form for a new request is put away; *New run...* brings it back. The page reads the database about every 0.7 seconds. Progress is a count of finished steps, never an estimate, and a run that nobody is working on is shown as interrupted.

## 9. Tests

Run on 2026-12-24, mock server and fake models only:

- **674 automated tests, all passed**, none skipped (596 after step 7b, 645 after 7c).
- The same requirements on five mock releases in both modes, before and after step 7d: identical results, requests, defects and writes (10 of 10).
- 17 faults were put into the new code on purpose, one at a time. All were caught; one only after its test was made stricter.
- 200 requirements: one refresh of the page takes about 0.07 seconds.

The 14 scenarios are in `tests/test_scenarios.py`, one test each:

| # | Scenario | How it is shown | State |
|---|---|---|---|
| 1 | Agents at the same time | Two agents wait for each other; one after another could not pass | IMPLEMENTED AND TESTED |
| 2 | Dependent tasks wait | Stored start and end times of a complete run | IMPLEMENTED AND TESTED |
| 3 | Structured messages | Read from the database, not through the program | IMPLEMENTED AND TESTED |
| 4 | Delegation through the orchestrator | The reviewer gets a second reading from API Testing | MOCK VERIFIED |
| 5 | A failure stops only what depends on it | Script Analysis fails, the plan is still made and reviewed | IMPLEMENTED AND TESTED |
| 6 | Safe retry | One failed step again; a step that wrote something is refused | MOCK VERIFIED |
| 7 | Pause and resume | Continued by a new program instance; test data created once | MOCK VERIFIED |
| 8 | Contradicting findings | The workflow file says yes, the server refuses: both kept, you decide | MOCK VERIFIED |
| 9 | Reviewer rejects a conclusion without evidence | The recorded requests are removed; the result stays, no conclusion is drawn | IMPLEMENTED AND TESTED |
| 10 | A reading agent cannot write | It tries to, with a valid write permission in its hands | IMPLEMENTED AND TESTED |
| 11 | No second test data after a crash | Copy of the database right after a creation; another test does it at every changing request | MOCK VERIFIED |
| 12 | The page shows the real state | Compared with the database while a run works | IMPLEMENTED AND TESTED |
| 13 | Results survive a restart | Agents, graph, timeline and history are the same in a new instance | IMPLEMENTED AND TESTED |
| 14 | Report from requirement to evidence | HTML, PDF, Excel and JSON are read back | IMPLEMENTED AND TESTED |

## 10. Limitations

| Topic | State |
|---|---|
| Any multi-agent run on a real Polarion | **Not done.** Section 12 describes it |
| Test data on a real Polarion | **Not done**, also not in the earlier stages |
| Real releases 2410, 2506, 2512 | BLOCKED: only a local 2606 is available for tests |
| Changing the configuration of a project | NOT IMPLEMENTED, on purpose: refused in code |
| Running a script to test it | NOT IMPLEMENTED, on purpose: scripts are read |
| Reviewer asking for one more attempt on test data | NOT IMPLEMENTED, on purpose: you approved those one by one |
| Approving a single step in the middle of a run | NOT IMPLEMENTED. You approve or reject the plan as a whole, after choosing its checks. An agent that needs more than you approved is refused, and the request is shown to you |
| The packaged programs (`.exe`) | IMPLEMENTED BUT NOT FULLY TESTED: they were not built again after stage 6 |
| Locks between two running copies of the program | NOT IMPLEMENTED: they work inside one copy |
| Stopping a request to a model that has started | The answer is ignored; the provider may still count it |

## 11. Security review

| Question | Answer | Shown by |
|---|---|---|
| Can a reading agent change something? | No. The Write Guard asks for the permission of the working agent at every request | scenario 10, `test_orchestrator.py` |
| Can it by asking another agent? | No. The orchestrator refuses requested work that writes | `test_collaboration.py` |
| Can something run without approval? | No. The approval belongs to exactly these checks; a change makes it void. A rejected plan can never be run | `test_agents.py`, `test_control_center.py` |
| Can the reviewer or a model turn something into PASS? | No. One function makes conclusions, and it only holds back | `test_review.py` |
| Can a crash repeat a write? | No. A started write is never repeated; its objects are listed for clean-up | scenario 11 |
| Are excluded servers contacted? | No. Refused at every request, also in an open session | `test_agents.py` |
| Are passwords or tokens stored or sent? | They stay in the Windows Credential Manager. The reason typed for a rejection is cleaned like every other text | `test_llm.py`, `test_control_center.py` |
| Text from Polarion or a model on the new page | Shown as text, never as HTML | `ui/control_center.py`, `ui/widgets.py` |

This was a review by the author of the code. An independent security test was **not** done.

## 12. How to run and set it up

Start: `.\run.ps1`. Tests: `.\run.ps1 -Test`. Nothing has to be configured to work without AI. A provider is added with *AI providers...*, the number of tasks at once on the tab *Agents*. How to add an agent or a provider in code: section 12 of the [plan](MULTI-AGENT-PLAN.md).

### Without a server

`python -m mock_polarion.serve 2606 --port 8810`, then an environment with `http://127.0.0.1:8810/polarion` (see the [README](../README.md)).

### The run on a real local Polarion that is still open

Only on a Polarion on your own computer, only in a project that you name for it, and never on an excluded server.

1. You sign in and enter the token yourself, on the page *Environments*.
2. **Reading only:** page *AI Workspace*, mode *Read-only inspection*, both ticks (*Read the scripts*, *Test the REST API*), two or three requirements. Nothing is changed. Compare the control center with what you know about the project.
3. **Pause, resume, restart** in the same run: *Pause*, close the program, start it, *Resume*.
4. **With test data**, only if you want it: you list the project under *Environments* as allowed for tests, choose *Controlled tests*, and read the approval. The run creates temporary Work Items, tries the workflow and deletes them. Look in Polarion that none is left.
5. Write the outcome into section 9 and 10 of this document, also what did not work.

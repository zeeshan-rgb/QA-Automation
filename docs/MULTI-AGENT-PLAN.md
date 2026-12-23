# Multi-agent execution: assessment and migration plan

Written 2026-12-23, before the first code change, and approved the same day. This is stage 7 of [AGENTIC-PLAN.md](AGENTIC-PLAN.md); its rules (section 1 there) stay in force. **Status: all four steps are built and tested on the mock server only (sections 8 to 11). The run on a real local Polarion, the last part of 7d, is still open.** The result as a whole: [MULTI-AGENT-DELIVERY.md](MULTI-AGENT-DELIVERY.md). Sections 1 to 7 are the plan as approved.

## 1. What exists today

**In short:** nine agents do real work, but they are steps in a fixed order, one after another, in one thread. There is no task graph, no parallel work, no messages between agents and no independent review.

| Wanted | Today | Where |
|---|---|---|
| Central orchestrator | Partly. `prepare` and `execute` call ten steps in a fixed order | `services/agents.py` |
| Task graph, parallel tasks, queue, priority | **Missing** | - |
| Pause | **Missing.** Stop and resume exist | `cancel`, `resume` |
| Retry | Only inside model calls and for read requests. A failed step needs *Resume* | `llm/gateway.py`, `polarion/transport.py` |
| Time limits | Per request, not per step | same |
| One failed step does not stop the others | **Missing.** Every failure ends the run | `_working`, `_step` |
| Structured messages, delegation | **Missing.** The activity list is text for people | `RunEvent` |
| Shared context | Partly. All agents write into one `AgentRun` object, without versions | `domain/agents.py` |
| Checkpoints, no repeated write | Built: every step is stored, a started write is never repeated | `RunStep.interrupted_write` |
| Approval bound to the exact checks | Built | `approve`, `_fingerprint` |
| Permissions | Built per person (application role) and per project (Write Guard). **Missing** per agent | `services/roles.py`, `polarion/safety.py` |
| Providers: Claude, OpenAI, Gemini, NVIDIA, Ollama, compatible; health check, model list, fallback, tokens | Built, tested with fake providers | `llm/`, `services/llm.py` |
| A model per agent, cost | **Missing.** One provider per run; tokens are counted, cost is not | - |

### The agents

| Agent in the brief | Today | Uses AI |
|---|---|---|
| 1 Requirement Analyst | Built | Yes |
| 2 Polarion Discovery | Built | No |
| 3 Test Strategy | **New.** The fixed rules make the tests; nobody looks for missing negative or boundary tests or sets priorities | - |
| 4 Configuration Validation | Built | No |
| 5 Workflow Validation | Built (scenarios); the *Test Execution* agent tries them | No |
| 6 Browser Automation | Built | No |
| 7 API Testing | **New.** Parts exist: permission questions to the server, live API description, endpoint list | - |
| 8 Script Analysis | **Engine built, no agent.** Only on the *Connect & Test* page | No |
| 9 Evidence & Log Analysis | Built | No |
| 10 Independent QA Reviewer | **New** | - |
| 11 Defect Analysis | Built | Optional explanation |
| 12 Reporting | Built, on request | No |
| (13) Test Execution | Built. Stays: the only one that creates test data | No |

### Can the existing code work in parallel? (tried on the mock server)

| Tried | Result |
|---|---|
| Inspection, health checks, script analysis and a permission question at the same time over one connection | Works, same number of results, **2.0 s instead of 5.0 s**, 4 requests at once |
| Evidence of one attempt while another task sends requests | **Wrong:** the attempt also recorded the 5 requests of the other task |
| Somebody connects again while a run is reading | The old connection is closed under the running work. Results become BLOCKED. In five tries never a false PASS or FAIL. **This can happen today**, for example with *Connect* on another page |
| Saving a run from several tasks | Not possible safely: each save writes the whole run, so the last one would undo the others |
| Test data and Work Item checks at the same time | Would count temporary test items as project data. Must exclude each other |

## 2. What does not change

- PASS and FAIL come only from `engines/testing` and `engines/roletest`.
- Writes only through the Write Guard, after an approval, in a listed test project. Excluded servers are refused at every request.
- Everything works without an AI provider. All existing pages, exports, saved runs and the command line keep working.
- Changing a project configuration stays refused in code. Committing is not a function of this program.

## 3. Architecture after this phase

```
ui/pages/agents.py            AI Workspace, extended: control center, graph, timeline, messages
services/agents.py            Stays the public entry: create, approve, resume, cancel + pause, retry
        |
services/orchestrator.py      NEW  runs a task graph: what may start, on which worker, with which permission
        |
engines/agents/graph.py       NEW  tasks, dependencies, cycle check, choice of agents (pure logic)
engines/agents/context.py     NEW  shared context with versions
engines/agents/catalog.py     extended: per agent its inputs, outputs, permissions, resources, model
engines/agents/strategy.py    NEW  Test Strategy
engines/agents/api_tests.py   NEW  API Testing
engines/agents/reviewer.py    NEW  QA Reviewer
        |
domain/tasks.py               NEW  Task, Message, ContextEntry, Finding, Review
infra/storage.py              migration 8: agent_tasks, agent_messages, agent_context (adds tables only)
```

### Task graph

```
Discovery ----+--> Configuration --+--> Strategy --> [Reviewer: plan] --> YOUR APPROVAL
Analyst ------+--> Workflow plan --+
Scripts ------+
                    after the approval
Browser ------+
API tests ----+--> Test Execution (writes, alone) --> Evidence --> [Reviewer: results] --> Defects --> Report
Read checks --+
```

The orchestrator leaves out what a request does not need, and says why. Tasks without a connection between them run at the same time.

### Rules of the scheduler

- **Threads, not a rewrite to `asyncio`.** All services are blocking and tested that way. A small thread pool gives the same parallelism without touching them.
- **At most 3 tasks at once** (adjustable from 1 to 6), so a Polarion server is not flooded.
- **Resources:** a task names what it needs. Reading is shared. Creating test data is exclusive for its project, also against reading Work Items there. The browser exists once.
- **Only the orchestrator writes the run.** An agent returns its result; it never changes the shared run itself.
- **Time limit:** a task over its limit is told to stop, and a late result is thrown away. A thread cannot be killed safely, so its resources are free only when it has really ended. A writing task is never abandoned: it finishes its clean-up.
- **Retry:** automatically only for reading tasks and only for temporary problems (network, rate limit), at most twice. Never for a write.
- **Pause:** running tasks finish, no new one starts.
- **A failed task** stops only what depends on it. Those tasks are shown as blocked, with the reason.

### Messages, delegation, context

- Messages have the fields and types of the brief and are stored. They go through the orchestrator; agents have no direct line to each other.
- **Delegation** is a request to the orchestrator. It checks the permission of the *receiving* task, that the graph stays free of cycles, and the limits (3 levels, 20 requested tasks and 500 messages per run). A task that writes and is not covered by the approval needs a **new approval**. So nobody can get around a permission by asking another agent.
- **Context** entries are never changed, only replaced by a newer version. A task stores which versions it used. If one is outdated, its result is marked and a reading task is repeated.
- Context and messages hold the ID of an environment, never a password or token.

### QA Reviewer

It judges with fixed rules, not with the code that made the result: is there evidence, does it show the expected effect, from this environment and release, after the approval, with the positive counter-test for a refusal, are negative tests missing, do two results contradict each other.

It may **only hold back** a conclusion, never create one:

| Result of the test engine | Reviewer agrees | Reviewer does not agree |
|---|---|---|
| PASS | PASS | NEEDS REVIEW, or INCONCLUSIVE without usable evidence |
| FAIL | FAIL | NEEDS REVIEW |
| PARTIAL PASS | INCONCLUSIVE | INCONCLUSIVE |
| BLOCKED, ERROR | BLOCKED | BLOCKED |
| not run | NOT TESTED | NOT TESTED |

The original result always stays visible next to it. A model may add questions ("what about ...?"), marked as advice.

### Permissions per agent

Every agent gets only the functions it is allowed to use. The orchestrator checks before a task starts, the services and the Write Guard check again.

| Permission | Agents |
|---|---|
| Read configuration | Discovery, Configuration, Workflow, Scripts |
| Ask a model | Analyst, Strategy, Reviewer, Defects (each optional) |
| Read through the API | API Testing, Test Execution |
| Browser, after you signed in | Browser |
| Read server logs | Evidence |
| **Create and delete temporary test items, after approval** | Test Execution only |
| Change the configuration, commit, delete project data | Nobody |

## 4. Steps

Each step ends with the full regression, new tests, updated documents and your decision.

| Step | Phases of the brief | Contents |
|---|---|---|
| **7a Foundation** | A, B, part of G | Fix the two problems from section 1 (evidence per task; a connection is not closed while in use). Task graph, scheduler, resources, limits, retry, pause, permissions per agent, migration 8. The existing agents move onto it with the **same results as before** |
| **7b Collaboration** | C, D | Messages, delegation, versioned context, Test Strategy, API Testing and Script Analysis agents, a model per agent, cost from prices you enter |
| **7c Review** | E | QA Reviewer for plan and results, contradictions, final conclusions, requirement-to-evidence table in all reports |
| **7d Dashboard and proof** | F, rest of G, H | Control center, graph, timeline, messages, agent details, retry button; the 14 scenarios of the brief from end to end; the final delivery document; a run on a real local Polarion with you |

### How the 14 required scenarios will be shown

| # | Scenario | Proof | Step |
|---|---|---|---|
| 1 | Independent agents at the same time | Two tasks wait for each other inside a test; without parallelism it cannot pass | 7a |
| 2 | Dependent tasks wait | Order of the stored start and end times | 7a |
| 3 | Structured messages | Stored messages of a run | 7b |
| 4 | Delegation through the orchestrator | The reviewer asks for one more test | 7b, 7c |
| 5 | A failure stops only what depends on it | A failing script analysis; the rest completes | 7a |
| 6 | Safe retry | A temporary error is repeated, a write is not | 7a |
| 7 | Pause and resume | Also after a restart | 7a |
| 8 | Contradicting findings | Configuration says yes, the real attempt says no | 7c |
| 9 | Reviewer rejects a conclusion without evidence | A PASS whose evidence was removed | 7c |
| 10 | A reading agent cannot write | Direct attempt and by delegation | 7a, 7b |
| 11 | No duplicate test data after a crash | Crash at every point of the writing task | 7a |
| 12 | The dashboard shows the real state | Compared with the database while a run works | 7d |
| 13 | Results survive a restart | New program instance on the same database | 7a |
| 14 | Report links requirement, result and evidence | In all four formats | 7c |

## 5. Not planned, on purpose

- **Running scripts of a project on this computer.** They need the Polarion server around them; an imitation would give results that prove nothing. The Script Analysis agent reads them (JavaScript syntax with Node.js if installed, Velocity, XML form, known bug patterns, API methods missing in the release).
- **Changing requests in the API Testing agent.** It reads and checks refusals with the approved test accounts. Only Test Execution creates anything.
- **Several browser windows at once.** There is one sign-in, by you.
- **Built-in model prices.** They change. You enter them if you want to see a cost.

## 6. Risks

| Risk | Answer |
|---|---|
| Parallel work gives other results than before | 7a compares every mock release: same results with 1 and with 3 tasks at once |
| A real server reacts differently to several requests at once | Limit of 3; can be set to 1. The mock cannot show this, only the real run in 7d can |
| Old saved runs | They stay readable and are finished in the old order; tested with saved runs of stages 1 to 6 |
| `services/agents.py` (868 lines) grows further | The scheduling moves to `services/orchestrator.py`; the entry points stay |
| Tests that depend on timing | Tests use fixed meeting points between tasks, not waiting times |

## 7. Decisions to confirm

1. Threads with at most 3 tasks at once, adjustable.
2. The reviewer can hold a conclusion back, but never turn anything into PASS or FAIL.
3. Script analysis reads scripts and does not run them.
4. The API agent only reads and checks refusals; test data stays with Test Execution.
5. Four steps, 7a to 7d, with your decision after each one.

## 8. Step 7a as built

| Feature | State |
|---|---|
| Task graph, scheduler, 1 to 6 tasks at once, exclusive use of a project, time limits, retries | Mock verified (`services/orchestrator.py`, `services/resources.py`, `engines/agents/graph.py`) |
| Pause, stop, resume, also after a restart | Mock verified |
| Permissions per agent, checked where the access happens | Mock verified (`domain/tasks.py`) |
| Evidence per task; a connection in use is not closed by a new sign-in | Mock verified |
| Crash before or after every changing request: no unknown and no duplicate test item | Mock verified |
| Same results as before, in both modes | Mock verified on five mock releases |
| Anything of this on a real Polarion | **Not tested** |

Different from the plan:

- **Only two pairs of today's steps can overlap:** configuration with workflow, and comparison with evidence. The analyst needs the names that Discovery reads, so those two stay in order. Step 7b adds two more pairs: scripts beside the rules and the analyst, and the REST API beside the browser.
- Migration 8 adds only `agent_tasks`. The tables for messages and context come with 7b, when something uses them.
- A test item is now recorded **before** the request that creates it. If its id is unknown after a crash, *Clean up test data* searches for the exact title. That search is not tested on a real server.

Limits: the locks work inside one running copy of the program. A second copy, or a person in Polarion, is not seen. An agent's code must not start threads of its own, because permissions and evidence belong to the thread of the task.

## 9. Step 7b as built

| Feature | State |
|---|---|
| Messages between agents, stored with the run (migration 9), at most 500 per run | Mock verified (`services/exchange.py`) |
| Delegation through the orchestrator: permissions, 3 levels, 20 tasks, no repetition, no circle; continued after a restart | Mock verified (`services/orchestrator.py`) |
| Versions of the shared context; a reading step with an outdated basis is repeated, a writing one only marked | Mock verified |
| Script Analysis agent (chosen per run) | Mock verified; a folder of real files is read in a test |
| API Testing agent (chosen per run), second reading of failed checks | Mock verified |
| Test Strategy agent: risk and gaps by fixed rules | Mock verified |
| Test Strategy with a model that proposes the missing checks | Tested with a fake model only |
| A model per agent, cost from prices a person enters | Tested with a fake model only |
| Same results as before when nothing new is chosen, in both modes | Mock verified on five mock releases |
| Anything of this on a real Polarion or with a real model | **Not tested** |

**Messages.** The orchestrator records the start and end of every task. Agents tell each other three things: Configuration Validation tells Test Strategy which names the project does not have; Script Analysis tells Defect Analysis what is wrong in which file; API Testing tells Configuration Validation when two readings differ. Two agents also ask the orchestrator for work (next paragraph). A message is data for the next step. It never sets a result.

**Delegation.** `t.ask(offer, why, **input)`. The orchestrator looks at the permissions of the agent that would do the work, not of the one that asks. A requested task can never create test data, open the browser or read server logs: you approved those for the planned steps only. A refusal is recorded with its reason. Used today by Test Strategy (match and prepare the checks it added) and by Configuration Validation (second reading).

**Context.** Four scopes: what the program knows (catalog, release rules; part of the program), project, run, and the working memory of one agent. A task declares what it reads. Reading anything else is an error in the program, so no dependency can go unnoticed. After five attempts an outdated step is only marked.

**API tests** only read. They ask: is a request without a sign-in refused, is an unknown Work Item answered with a proper error, does each test token belong to its account, may a role really read a Work Item, and does the server offer the action a requirement demands. Each identity has a connection of its own. Their results are part of the same test run and count for its verdict.

Different from the plan:

- The model of Test Strategy is **off** until you choose one on the tab *Agents*. Otherwise every run would cost more than before.
- Script Analysis and API Testing are off until you tick them for a run.
- A second reading exists only where the project offers another API than the one used first. Otherwise it says "no second source". On older releases that is often the case for custom fields.
- Questions about a run use the provider of the run, not one of their own.

## 10. Step 7c as built

| Feature | State |
|---|---|
| QA Reviewer for the plan, before your approval: words that are not in the requirement, a check that expects the opposite, a missing negative test, two checks that cannot both pass | Mock verified (`engines/agents/reviewer.py`) |
| QA Reviewer for the results: evidence, environment, project, release, approval, counter-test, stored configuration | Mock verified |
| A conclusion for every result and requirement, next to the result of the test engine | Mock verified (`domain/review.py`) |
| Contradictions: both findings kept, the likely source named, open ones reported to you | Mock verified |
| The reviewer asks for a second reading through the orchestrator (only when *Test the REST API* is ticked) | Mock verified |
| Requirement-to-evidence table in HTML, PDF, Excel and JSON | Mock verified; the files are read back in a test |
| Questions of a model about the plan | Tested with a fake model only |
| Same results, server calls and defects as before 7c | Mock verified on five mock releases |
| Anything of this on a real Polarion or with a real model | **Not tested** |

**What the reviewer looks at.** It does not use the code that made the result. For a real attempt it reads the recorded requests: was the change accepted *and* read back, or was there an answer that refuses (400, 403, 409, 422; a missing sign-in or a missing object is no refusal). For a comparison it looks the names up in the stored configuration again. For a refusal it wants to see that something else is not the reason: the same action worked otherwise, or the files give the same reason.

**What it can do.** `conclude()` in `domain/review.py` is the only place where a conclusion is made. PASS and FAIL come out only if the test engine put them in, and only without an objection. The verdict of the run stays the one of the test engine.

**A requirement** is PASS only if every part of it was tested and confirmed. One confirmed FAIL makes it FAIL. A sentence no rule understands, or a planned check you did not approve, makes it INCONCLUSIVE.

**Contradictions.** Something that really happened settles the question, because a file cannot undo it. A refusal does not: it can always have another reason. Then the conclusion is NEEDS REVIEW and you decide.

Different from the plan, and limits:

- The review has three steps: the plan, doubtful results (only when the REST API is tested) and the results. A step that asks for work ends before that work starts, so asking and judging cannot be one step.
- "One more test" is always one more **reading**. The reviewer cannot ask for an attempt on test data: you approved those one by one. It names what is missing instead.
- The model of the reviewer is **off** until you choose one. Its questions are advice and change neither the plan nor a conclusion.
- Results of the API tests count for a requirement only when they speak against it.
- Compared are findings about the same check. Two different requirements that cannot both hold are named in the review of the plan.
- A PASS about a right that rests on the server's answer for a user with several roles is held back if the files do not grant it to the role. That answer is about all roles together.
- Runs of earlier versions show "not reviewed". *Read logs from a folder...* on such a run also reviews it.

## 11. Step 7d as built

| Feature | State |
|---|---|
| Control center: all agents, task graph, timeline with history, details of an agent | Mock verified (`services/monitor.py`, `ui/control_center.py`) |
| Everything on it comes from the database; compared with it while a run works | Mock verified |
| One failed step again, other failed steps untouched; never after a possible change in Polarion | Mock verified (`AgentService.retry`, `Orchestrator.run(only=...)`) |
| Rejecting a plan, with a reason; it can never be run afterwards | Mock verified (`AgentService.reject`) |
| The 14 scenarios of the brief, one test each | Mock verified (`tests/test_scenarios.py`) |
| Delivery document | [MULTI-AGENT-DELIVERY.md](MULTI-AGENT-DELIVERY.md) |
| A run on a real local Polarion | **Not done.** Needs you: sign-in, token, and the project to use |

**What the page shows.** Progress is the number of finished steps. A duration comes from the stored start and end of the attempts. If the program was closed in the middle, the step is shown as interrupted and the time after that is not counted as work. Long pauses, for example until you approve, are drawn short and marked grey.

**Retry or Resume.** *Resume* tries everything that is not finished. *Try again* takes one failed step and what waits for it; if another step is still failed, the run says so and stays stopped.

Found while testing: a FAIL for a missing field did not say where it had been looked for. Results about fields now name the file of the definition, or the fields that were read.

Limits: you approve or reject a plan as a whole. The names of the tabs that show an agent's results are not linked from its details.

## 12. How to add an agent or a provider

**An agent**

1. `engines/agents/catalog.py`: a name and an `AgentInfo` with its purpose and the smallest set of permissions (`may`), its time limit, its retries and what it may ask others for (`asks`).
2. The work itself in `engines/`, without threads and without access to the database.
3. `services/agents.py`: a method that gets `t: Working`. It reads `t.run`, writes its result to `t.run`, its outcome to `t.step.detail`, and talks through `t.tell`, `t.inbox` and `t.ask`.
4. A `_task(...)` in `_plan_tasks` (before the approval, only reading) or `_check_tasks`, with `needs`, `reads`, `gives` and `uses`, and a step in `_new_steps`.
5. If it stores a new kind of result: a field in `AgentRun` and an entry in `CONTEXT` (`services/exchange.py`).
6. Tests: what it does, what it must not do, and what happens when it fails.

The page, the activity, the messages and the report show the new step without further work.

**An AI provider**

A service that speaks the OpenAI format needs no code: *AI providers... > New > Other OpenAI-compatible server*. Any other one needs a value in `ProviderType` (`domain/agents.py`), a client in `llm/` and an entry in `llm/registry.py`. Agents never name a provider; they get one from `provider_for(run, agent)`.

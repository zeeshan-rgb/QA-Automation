# Requirement sentences the tool understands

These rules use **no AI** (the optional AI Workspace adds proposals on top; it does not change the rules). The tool matches each sentence of a requirement (and each acceptance criterion) against the fixed patterns below. A sentence that matches no pattern is **never guessed**: it is listed on the *Requirements & generated tests* tab as "not automatable". Vague wording ("fast", "user-friendly") is reported as "ambiguous". The code is `src/pavs/engines/requirements/rules.py`; every example below is covered by `tests/test_requirements.py`.

Names can be written as the display name ("Internal Reviewer") or the id (`internal_reviewer`); case and punctuation are ignored. A name is looked up in the configuration read from the project when the tests run.

| You write (examples) | Check generated | How it is checked |
|---|---|---|
| "Create a role called Internal Reviewer." / "The role Internal Reviewer exists." | Role exists | Role list of the project (SOAP, or `roles.xml` / `project-roles.xml`) |
| "Internal Reviewer **can** comment on Work Items." / "... **has permission to** read Work Items." | Permission granted | **Server answer** (SOAP `hasPermission`) for a real user who holds the role; if no such user, the permission files only, reported as *partial pass* |
| "Internal Reviewer **cannot** / **must not** / **should not have permission to** modify or delete them." | Permission denied (one check per verb) | Same as above |
| "The role ... should have permission to **review** Work Items" | Read + comment permission | Documented mapping: Polarion has no "review" permission, so *review* = `WorkItem.read` + `Comment.create` |
| "The field Reviewer is **mandatory** / **required** for Requirement work items." / "Saving a Requirement without Reviewer is rejected." | Field required | Custom field definition `required`; if only a workflow action requires it, *partial pass* |
| "The field X is **optional**." | Field optional | Same |
| "The field X is **read-only**." | Field read-only | Read-only field rules (needs the SVN reader; UI-only setting) |
| "Create a custom field called Safety Class of type Enumeration for Requirement work items." | Field exists (+ type) | Custom field definitions for that Work Item type |
| "Define a work item type called Risk." | Type exists | Work Item type enumeration |
| "The Priority enumeration must **contain** the values High, Low and Medium." | Enumeration options present | Enumeration options (also *must not contain*) |
| "Requirement work items **can move from** Draft **to** Reviewed." | Transition allowed | Workflow definition (needs the SVN reader) |
| "Requirement work items **cannot move from** Approved **to** Draft." | Transition blocked | Workflow definition |
| "The **review action requires** the field Reviewer for Requirement work items." / "Reviewer is required **when reviewing**." | Action requires field | Workflow action's required fields |
| "The workflow has a status called Escalated." / "The status becomes Reviewed." | Status exists | Status enumeration + workflow |
| "Add a link role called verifies." / "The link role verifies must exist." | Link role exists | Link role enumeration |
| "The link role verifies must not exist." / "There must be no document type called draft." (also for roles) | It does not exist | Link role enumeration, document types, role list |
| "Add a document type called Specification." | Document type exists | Document type enumeration |
| "**Every** Requirement **must be linked to** a Test Case." | Traceability | **Measured on the real Work Items** (either link direction): PASS when all are linked, FAIL with the unlinked ids and the coverage %. If the Work Items cannot be read, it falls back to *partial pass* (the configuration allows such links) |
| "The **"+" menu above** / **below the title** of a Requirement must [not] **offer** "Parent Requirement"." | Menu entry shown | **Seen in the browser** on the pages you name in the AI Workspace (*Pages to look at*); BLOCKED when no page was opened |
| "**Links with the role** "is derived from" must [not] be **shown above** / **below the title** / **in the Linked Work Items table**." | Place of a link | Same. BLOCKED when no opened page has such a link |
| "**The field** Severity must [not] be **shown on the page / form** of a Requirement." | Field or section shown | Same |
| Given / When / Then lines | One criterion per scenario; the sentences inside are matched as above | |

## Verdicts
- **PASS / FAIL**: a real comparison was made, with the evidence listed.
- **PARTIAL PASS**: checked from the configuration files only, or only part of the statement could be checked.
- **BLOCKED**: the data needed could not be read (for example, no SVN reader for workflow definitions). The result says what is missing and how to fix it.
- **NOT TESTABLE**: no automatic mechanism exists for it.

## What it does not do
- It does not interpret free-form prose, performance, usability or appearance requirements.
- It does not invent tests. Only what the requirement states is tested; "boundary" cases are not generated.
- By default it does not create or change anything in Polarion. With **Behavioural tests** switched on (and a test project approved) the permission and workflow-transition statements above are also **really tried**: transitions on a temporary Work Item, permissions as a test account. The AI Workspace in the mode *Controlled tests* also tries what must be **refused**: a forbidden transition, and an action without a field or link it demands. See the README for the safety rules.
- It judges the user interface only on Work Item and document pages that you name, and only for the three browser patterns above. It does not judge LiveReports, colours or layout.

## Changing or adding patterns
Edit the rule functions and vocabulary lists at the top of `rules.py`, add an example to `tests/test_requirements.py`, and update this table.

# Security assessment

Done on 2026-12-23 by reading the code and with tests on the mock server. It is a review by the developers, **not an independent penetration test**, and no real server was attacked or changed for it.

## 1. What has to be protected, and from what

| To protect | From |
|---|---|
| Polarion projects | Changes nobody approved, by a mistake of this program or a proposal of a model |
| Passwords, tokens, API keys | Ending up in the database, logs, reports, screenshots or in a request to a model |
| Requirement texts and configuration | Leaving the computer without a decision by a person |
| Servers that must not be touched | Any connection |
| The Windows account of the user | A document, project name or server answer that makes this program contact another computer |

## 2. What is in place, and the test that shows it

| Protection | Where | Test |
|---|---|---|
| Read-only unless approved; writes only in listed test projects; typed name for production | `polarion/safety.py` | `test_safety_and_redaction.py`, `test_workflow_agent.py` |
| A model has no tools, its proposals are checked by code and approved by a person | `engines/agents/analyst.py`, `domain/requirements.py` | `test_agents.py` |
| What is executed is exactly what was approved (fingerprint) | `services/agents.py` | `test_a_scenario_changed_...` |
| Excluded servers: checked before connecting **and at every single request** | `services/access.py`, `polarion/transport.py` | `test_excluded_server_gets_no_request` |
| Secrets only in Windows Credential Manager; removed from exchanges, logs, reports and model requests | `infra/vault.py`, `infra/redaction.py` | `test_security.py`, `test_llm.py`, `test_stage6.py` |
| Text from outside is shown as text and never loads anything | `ui/widgets.py` (`plain`, `plain_labels`, `TextView`) | `test_text_from_outside_is_never_read_as_html` |
| Reports: HTML is escaped, spreadsheet formulas are neutralised | `reporting/` | `test_security.py`, `test_evidence_agent.py` |
| No redirects are followed, so a sign-in cannot be passed on to another server | `polarion/transport.py`, `llm/http.py` | `test_audit_fixes.py`, `test_llm.py` |
| TLS certificates are verified; switching that off is a visible choice per environment | `polarion/transport.py` | - |
| Browser agent: the person signs in; requests that change something are stopped | `engines/testing/ui_browser.py` | `test_ui_browser.py` |

## 3. Found in this review and fixed

| Finding | Risk | Fix |
|---|---|---|
| Text from requirements, server answers and error messages was shown in windows that also understand HTML. A text such as `<img src="file://...">` made the program load that address | High. On Windows this can send the sign-in hash of the user to another computer, just by looking at an imported document | Such text is always shown as plain text. The text windows cannot load anything any more. A test opens every page with such texts, and another one fails if new code goes around the protection |
| A server added to the exclusion list while a session was open could still be used by the older pages. Only the settings page closed the session, and only in its own window | Medium | The list is checked at every request, also for work that already runs |
| Long answers were cut before secrets were removed. A secret exactly at the cut left its first characters | Low | Secrets are removed first |
| Tokens (JWT) and session numbers that the program did not know were not removed. Server logs can also hold `password: ...` written by a script | Low | Both are recognised. The rule for `password: ...` applies to server logs only, because in a requirement it is ordinary text |

## 4. Third-party packages

Checked with `pip-audit` on 2026-12-23.

| Package | Finding | Meaning here |
|---|---|---|
| pypdf 7.0.0 | CVE-2026-150312: a crafted PDF uses very much memory. Fixed in 7.2.0 | **Applied**, because requirements can be imported from PDF. **Fixed on 2026-12-23:** updated to 7.2.0, and `pyproject.toml` no longer accepts an older version. An existing installation needs `python -m pip install -e .` once |
| pillow 13.0.0 | CVE-2026-137940, no fixed version yet | Does not apply: the affected function is not used |
| filelock 4.2.9 | Several, fixed in 4.3.0 | Not part of the application, only of development tools |

## 5. Known limits

- **The exclusion list compares host names.** Another name or the IP address of the same server is not recognised. Enter all of them.
- **Application roles are a guard rail, not a security boundary.** Who can use the Windows account can also change the local database.
- **The local database is not encrypted.** It holds requirement texts, results, user IDs and log excerpts. Reports hold the same: look at them before passing them on.
- **Unknown secrets in free text** are only recognised by their form (tokens, `password=`, session numbers).
- **The executables are not signed.** Windows may warn. Give the file hash to the people who allow programs.
- **Not reviewed:** Polarion itself, the AI providers, and what they do with the text they receive.

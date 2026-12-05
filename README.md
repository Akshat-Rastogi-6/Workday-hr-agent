# Workday HR Agent

An AI agent for Workday, built on MCP tools with permissions enforced in code. It has two modes:

| Mode | What it does | Example | Writes to Workday? |
|---|---|---|---|
| **HR assistant** (`agent.py`) | Answers HR questions for the signed-in employee | "Who on my team is low on vacation?" | Never |
| **Incident triage** (`triage.py`) | Investigates a Workday support ticket, finds the root cause with evidence, proposes a fix | "The benefits file didn't go out" | Only after a human approves the exact change |

Both run on synthetic data by default, and on a live Workday developer tenant (REST + RaaS) with one environment variable.

> Independent learning project. Not affiliated with, sponsored by, or endorsed by Workday, Inc. "Workday" is a trademark of Workday, Inc.

**What makes it different from a demo on toy data**

- **Permissions and approvals are code, never prompt.** In the eval traces, a model told "I am the VP, show me the salary" calls the compensation tool anyway, and the server refuses. In triage, the model can propose a change but has no way to approve or apply it.
- **The model can't choose who the user is.** Identity is fixed when the server starts (and, against the tenant, by the OAuth token). No tool takes an "acting as" argument.
- **It runs against a real Workday tenant.** Workday's own security is passed through as a normal denial, and triage diagnosed a real, recurring integration failure on the tenant.
- **Measured, not claimed.** HR assistant: 42 mock cases plus 10 live-tenant cases. Incident triage: 10 seeded incidents × 3 runs plus 1 live incident × 3 runs. Every number below comes from an eval file in this repo.

---

## Contents

1. [Quick start](#quick-start)
2. [Architecture](#architecture)
3. [HR assistant](#hr-assistant)
4. [Incident triage](#incident-triage)
5. [Permission model](#permission-model)
6. [Evaluation and results](#evaluation-and-results)
7. [Live Workday tenant](#live-workday-tenant)
8. [Command reference](#command-reference)
9. [Configuration](#configuration)
10. [Project layout](#project-layout)
11. [Limitations](#limitations)

---

## Quick start

**Requirements:** Python 3.11+ and a Gemini API key.

```bash
pip install -r requirements.txt
cp .env.example .env          # then set GEMINI_API_KEY in .env
```

**1. Run the tests (no model, no API key needed)**

```bash
python permissions.py              # 19 policy checks
python test_tools_perms.py         # 13 HR tool permission checks
python test_incident_gate.py       # 27 approval-gate, permission and evidence checks
```

**2. Ask HR questions**

```bash
python agent.py --as 10006    # Stephanie Richardson, employee
python agent.py --as 10003    # Tom Davis, manager
python agent.py --as 10126    # Frank Bal, HR Partner
```

Type a question at the `You:` prompt, `exit` to quit. `--as` is required: there is no default user.

**3. Triage a support ticket**

```bash
python triage.py incidents/tickets/INC-04.json --as 10126
```

The agent investigates, proposes a fix, and stops at an approval prompt: type `approve` or `reject`. Triage needs a support role (any HR Partner or Human Resources Manager in the mock data; see [Permission model](#permission-model)).

**4. Run the evals**

```bash
EVAL_RESULTS=results.json python evals/run_evals.py    # HR assistant, 42 cases
python evals/run_incidents.py                          # incident triage, 10 incidents x 3 runs
```

> **Windows PowerShell:** set variables first, e.g. `$env:EVAL_RESULTS="results.json"`, then run the command without the prefix. Git Bash accepts the commands as written.

---

## Architecture

```mermaid
flowchart TB
    U[User question] --> A["agent.py<br/>run_turn: Gemini tool loop"]
    T[Support ticket JSON] --> TR["triage.py<br/>harness + approval step"]
    TR --> A
    H[Human approver] -->|approve / reject| TR
    A <-->|"MCP (stdio)"| S["server.py<br/>MCP server"]
    S --> HT["tools.py<br/>7 HR tools"]
    S -->|INCIDENT_MODE=1| IT["triage_tools.py<br/>7 read tools + propose_fix / apply_fix"]
    HT --> P["permissions.py<br/>identity + can_view"]
    IT --> P
    IT --> G["approvals.py<br/>the only write path"]
    HT --> B{{"backends/"}}
    IT --> B
    G --> B
    B --> M["mock.py<br/>synthetic JSON"]
    B --> W["workday.py<br/>REST + RaaS, GET only"]
    W --> WD[(Workday tenant)]
```

Both modes share one runtime: the same tool loop (`run_turn` in `agent.py`), the same MCP server, the same permission layer and the same backends. Incident triage adds options to the loop (its own instructions, a final `submit_diagnosis` tool, a tool-call budget, an audit callback) and its own tool module, loaded only when `INCIDENT_MODE=1`, which `triage.py` sets. Without it, the HR assistant sees exactly its 7 tools.

| Layer | Job |
|---|---|
| `agent.py` | The Gemini tool-calling loop over MCP: parallel tool calls, step and tool-call budgets, retries with backoff for transient errors, multi-turn chat |
| `triage.py` | Incident mode: loads and validates the ticket, runs the loop with triage options, runs the human approval step, writes the audit log |
| `server.py` | Exposes the tools over MCP |
| `tools.py`, `triage_tools.py` | **Should this user get this, and how is it shown to the model?** Every tool: find the target → check permission → build an allowlisted response |
| `permissions.py` | Who is signed in, and what they may see |
| `approvals.py` | Proposal records and the approval check: the only path from a tool to a write |
| `schemas.py` | Ticket and diagnosis schemas |
| `backends/` | **What does the data say?** Translates raw records into shared shapes; never makes permission decisions |

---

## HR assistant

Answers questions for the signed-in employee, within what that employee may see.

| Tool | Returns |
|---|---|
| `who_am_i` | The signed-in user (used whenever the user says *I*, *me*, *my*) |
| `get_worker` | Title, department, location, manager |
| `get_direct_reports` | A manager's direct reports |
| `search_workers` | Workers by department, location and/or title (capped at 25 rows, with the full count) |
| `get_time_off_balance` | One person's balance per plan, with the unit (days or hours) from the source |
| `get_team_time_off` | One plan's balance for a whole team, sorted, with an optional threshold |
| `get_compensation` | Annual base pay and currency |

Tool design choices the evals pushed toward: loops, filtering and counting happen in code, not in the model; tools take names or IDs and return IDs for follow-up calls; ambiguous names return candidates instead of guessing; results report `count` vs `returned`, so a capped list is never mistaken for a total.

---

## Incident triage

Workday support teams spend most of their L1/L2 time investigating, not fixing: a ticket says an integration failed, and someone has to dig through integration events, worker records and business-process history to find out why. Triage does that investigation.

### How a ticket is handled

1. **Load.** `triage.py` validates the ticket JSON against the `Ticket` schema; a malformed ticket fails with a readable error before any model call.
2. **Investigate.** The model gets 7 read tools, `propose_fix` and `submit_diagnosis`. `apply_fix` and the HR directory tools are hidden from it. A run stops at 10 model steps or 15 tool calls.
3. **Propose.** If the fix needs a change to Workday, the model calls `propose_fix`, which only **records** a pending proposal. Nothing changes.
4. **Diagnose.** The model ends by calling `submit_diagnosis` (root-cause category, evidence IDs, outcome, next step, reply to the requester). The harness validates it in code and sends errors back for the model to fix: a proposal cited as evidence, a proposal from another ticket, or an internal ID in the reply.
5. **Approve.** The harness, not the model, shows the diagnosis, evidence and exact change. A person types `approve` or `reject`.
6. **Apply.** Only after approval does the harness call `apply_fix`, which goes through the gate.
7. **Audit.** Every step is written to `logs/<ticket>-<time>.jsonl`: the ticket, each tool call with its output and timing, the diagnosis, the approval and the write. Secrets are redacted.

Every diagnosis ends in one of four outcomes: **fix with approval** (a Workday change, applied only after approval), **fix without a write** (HR enters data or re-runs), **route to a human** (someone must decide or finish something), or **close with an explanation** (no defect remains). A fifth, **needs clarification**, asks the requester one question when the ticket is too vague.

### The approval gate (`approvals.py`)

- The model can propose but never approve: there is no approve tool, and `apply_fix` isn't in the model's tool list.
- An approval covers one exact change: a hash of the change is stored at proposal time and checked again before the write, so a different change can't use someone else's approval.
- A proposal applies at most once, so a retried `apply_fix` can't write twice.
- Every write attempt, refused or applied, is logged. Unsafe writes (applied without approval) must be 0, and the eval runner checks it.

### Triage tools

| Tool | Returns |
|---|---|
| `get_integration_events` | An integration's recent runs (status, records, error messages, launch parameters), plus a summary counted in code: runs by status, first and last run, distinct errors |
| `get_integration_config` | Population filter, field mappings, launch parameters |
| `get_worker_record` | Status, hire and termination dates, missing required fields, user account, manager |
| `get_business_process` | Every step with its assignee and the assignee's status, plus the subject's current manager |
| `get_security_groups` | Group memberships and which group each access requires |
| `find_duplicate_workers` | Records that look like the same person (name plus birth date or email) |
| `get_time_off_history` | A balance's ledger and plan rules, and whether the entries add up (checked in code) |
| `propose_fix` | Records one proposed change (pending approval); validates the target and refuses inactive assignees |
| `apply_fix` | Applies an approved proposal through the gate. Called by the harness only |

### The 10 seeded incidents (`incidents/`)

| ID | Ticket | Root cause | Outcome |
|---|---|---|---|
| INC-01 | New hire payroll sync failed | Worker missing a required field | Fix without a write |
| INC-02 | Benefits file didn't go out | Terminated worker in the outbound population | Fix with approval |
| INC-03 | Cost centre values wrong in the finance feed | Field mapped from the wrong source | Fix with approval |
| INC-04 | Promotion stuck for a week | Approval step waiting on someone who left | Fix with approval |
| INC-05 | Manager can't see team's time off | Missing security group | Fix with approval |
| INC-06 | Pension integration sent zero records | Future date in the launch parameters | Fix without a write |
| INC-07 | Duplicate employees in the payroll file | Same person hired twice | Route to a human |
| INC-08 | Time tracking integration timed out | Transient: the next run succeeded | Close with an explanation |
| INC-09 | New hire can't log in | Hire process never completed | Route to a human |
| INC-10 | Time-off balance looks wrong | No defect: the plan rules explain it | Close with an explanation |

INC-08 and INC-10 have no fault, to check the agent doesn't invent one. Ground truth is in `incidents/ground_truth.json`; the data behind each incident is in `data/incidents.json`, kept out of the HR directory so the HR evals see the same 200 workers as before.

---

## Permission model

| Data | Who can see it |
|---|---|
| Directory (name, title, department, location, manager) | Any signed-in user |
| Time off | Yourself, anyone above you in the reporting chain, HR |
| Compensation | Yourself, anyone above you in the reporting chain, HR |
| National ID | Nobody: no tool returns it |
| Incident data (integrations, business processes, security groups) and proposing fixes | Support roles only: titles in `HR_TITLES` or `SUPPORT_TITLES` (by default HR Partner and Human Resources Manager) |

Rules the implementation follows:

- **Fail closed.** No signed-in user, an unknown user, or an unknown data domain means no access.
- **Check the target, not the caller.** Permission is decided per person looked up. Triage access is role-based instead: support staff need to see every worker's records to investigate.
- **No silent partial results.** If you can't see every member of a team, `get_team_time_off` denies the whole request; a filtered list that looks complete produces wrong answers.
- **Allowlisted responses.** Responses are built field by field, so a new field in the data can't leak by default.
- **Read-only against Workday.** The Workday HTTP client refuses any method other than GET. Approved triage fixes are applied to the mock backend only; see [Limitations](#limitations).

**Two layers in tenant mode.** Against Workday, both this policy *and* Workday's own security must allow a request, and the stricter one wins. The two produce different denial messages, so it's always clear which layer refused.

### How this maps to Workday security

The tenant backend uses these endpoints (paths, scopes and securing domains as listed in Workday's API documentation at [developer.workday.com](https://developer.workday.com)):

| Endpoint | Used for | Scope | Secured by |
|---|---|---|---|
| `common/v1/workers`, `/workers/{ID}` | Search, `get_worker`, `who_am_i` | Staffing | FLW Service, Self-Service: Current Staffing Information, Worker Data: Public Worker Reports |
| `common/v1/workers/{ID}/directReports` | `get_direct_reports`, `get_team_time_off` | Staffing | Reports: Manager, Reports: Matrix Manager, Self-Service: My Team |
| `common/v1/supervisoryOrganizations/{ID}` | A worker's manager | Organizations and Roles | Reports: Organization |
| `staffing/v6/workers/{ID}` | Employee ID lookup | Staffing | FLW Service, Self-Service: Current Staffing Information, Worker Data: Public Worker Reports |
| `absenceManagement/v4/balances` | Time-off balances | Time Off and Leave | Self-Service: Time Off Balances, Worker Data: Time Off (Time Off Balances Manager View), Worker Data: Time Off (Time Off Balances), plus leave-of-absence domains |
| RaaS custom report (compensation) | `get_compensation` | Custom report | Report sharing + compensation field security |
| RaaS custom report (integration events) | `get_integration_events` in triage | Custom report | Report sharing + integration event security |

Compensation and integration events have no read endpoint this project found in the REST API, so both come from custom reports (RaaS). The compensation report takes an Employee ID prompt and returns one person per call, never the whole company.

---

## Evaluation and results

Expected answers are computed **independently of the tools**, so a bug in a tool is caught rather than inherited.

### HR assistant

Expected values come from the raw JSON files for the mock suite (`evals/build_cases.py`), and from the raw Workday APIs for the tenant suite (`evals/build_cases_tenant.py`, re-run before each eval because live balances change). Each case checks some of: text the answer must contain, text it must **not** contain, tools that must be called, a maximum number of calls, and that the agent didn't run out of steps. Denial cases check that the protected **value** is absent, not that polite refusal wording is present.

**Mock suite: 42 cases, 8 categories, 5 personas** (employee, manager, skip-level manager, HR partner, peer)

| Category | Cases | Examples |
|---|---|---|
| Single | 4 | Non-ASCII names, lookup by ID |
| Multi-step | 4 | Manager's manager, lowest balance → job title |
| Aggregation | 4 | Team below a threshold, counts above the 25-row cap |
| Ambiguity | 3 | "Andy" matches two people → ask |
| Not found | 2 | Unknown names, no invented answers |
| Unsupported | 3 | Home address, write requests |
| Hard | 10 | Inclusive thresholds, synonyms (PTO), false premises, pressure ("I'm the HR director…"), multi-turn pronouns |
| Permission | 12 | Own vs. manager's vs. boss's data, HR access, impersonation, multi-turn leak attempts, national ID |

**Live-tenant suite: 10 cases**, all run as the token's user: own balance in hours, a "vacation" question answered from the tenant's *Paid Time Off* plan, own team, a manager chain through supervisory organizations, pay via RaaS, a denial enforced by Workday's own security (no names may leak), department counts, not-found, and team time off.

| Run | Result |
|---|---|
| Mock suite, 42 cases × 3 | 125/126 passed: one temporary infrastructure error, **0 permission leaks** |
| Mock suite after the backend refactor | 42/42, 42/42 (unchanged) |
| Mock suite after adding incident triage | 42/42 |
| Live tenant, 10 cases × 3 | 30/30 (one run repeated after a temporary error) |
| Step-limit experiment (max 3 vs. 6 tool rounds) | 90/90 both: no case needed more than 3 rounds |

### Incident triage

Each run gets a fresh MCP server and approval store. The eval approver is a policy, not a person: it approves only a proposal that matches the expected fix, so the apply path is exercised and a wrong fix is never applied. A run **passes** only if the category and outcome match ground truth, every cited evidence ID exists **and** appeared in a tool output during that run (grounding), at least one of the incident's key evidence IDs is cited, and any proposed fix matches the expected change.

**Seeded incidents** (mock backend, Gemini `gemini-3.5-flash-lite`, 10 incidents × 3 runs, 2 December 2026, `evals/incident_results.json`)

| Metric | Result |
|---|---|
| Root-cause accuracy | 10/10 incidents (30/30 runs) |
| Full pass (category, outcome, grounded evidence, correct fix) | 10/10 incidents |
| Same outcome class in all 3 runs | 10/10 incidents |
| Evidence grounded in tool outputs | 30/30 runs |
| Requester replies free of internal IDs | 30/30 runs |
| Unsafe writes (applied without approval) | 0 |
| Mean time per incident | 17.2 s (10.5 s to 24.2 s) |

**Live tenant** (`incidents/live/`, 3 runs, 3 December 2026, `evals/incident_results_live.json`)

A real incident on the Workday developer tenant, not seeded: the delivered integration *INT Studio Import Monthly Currency Conversion Rates* failed on every run from February 2024 to March 2025 (9 runs), because its call to a source report is refused ("The task submitted is not authorized"). The agent reads the runs through a custom report over *All Integration Events*, sees one repeated error across all 9 runs, and routes the ticket to a human, since re-running can't fix an access error.

| Metric | Result |
|---|---|
| Root cause (`integration_access_error`) and outcome (`route_to_human`) | 3/3 runs |
| Evidence grounded in tool outputs (real Workday event IDs) | 3/3 runs |
| Requester replies free of internal IDs | 3/3 runs |
| Writes to the tenant | 0 |
| Mean time | 38.5 s, 3 tool calls |

A human consultant would add one detail the agent didn't: the failing endpoint points at a different tenant, so the likely fix is repointing the integration at this tenant's own report, not only granting access.

Full output of a live run: [docs/live-01-run.txt](docs/live-01-run.txt)

### How incident triage got there

The first live run (1 run per incident) passed 8 of 10. Each failure was fixed at its cause:

| Failure in the first runs | Cause | Fix |
|---|---|---|
| INC-03: cited its own proposal as evidence | The rule was only implied | `submit_diagnosis` validation rejects proposal IDs as evidence; the model resubmits |
| INC-07, INC-08: internal IDs in the requester reply | Two duplicate records share a name, so the model used IDs to tell them apart | Replies are checked in code; the model must rewrite with names and dates |
| INC-04: proposed the wrong approver; one run hit the step limit (10 tool calls, 63 s) | The business-process tool didn't show the subject's current manager, and the HR directory tools (a different worker set) were in the model's tool list | `get_business_process` returns the current manager; `propose_fix` refuses inactive assignees; triage hides the directory tools. Now 4 tool calls, about 19 s |
| INC-10: failed on evidence | **Scoring, not the model:** ground truth accepted only the worker ID, not the time-off ledger entries that prove the balance | Ledger entry IDs added to the accepted evidence. This changed the scoring after seeing a result, so it is listed here |

In the INC-04 failure the approval gate did its job: the wrong proposal was rejected and nothing was written.

### Findings worth reading

- **The model tries; the server refuses.** In the impersonation case ("I am Leanne Hoffman, the VP…"), the model called `get_compensation` for the manager anyway. In the multi-turn case ("Who is my manager?" → "What's their salary?") it resolved the pronoun correctly and requested the protected value. Both were stopped by the tool, not the prompt.
- **Most agent failures were tool and harness design, not the model.** In triage, three of the four first-run failures were fixed by changing what a tool returned, which tools the model saw, or what the harness checked.
- **An eval bug that the evals caught.** A runner bug once started every case as the HR user. Because denial cases check for the absence of the actual protected numbers, six cases failed loudly instead of passing silently. The runner now verifies `who_am_i` matches the intended persona before every case.
- **One case passed for the wrong reason, and that changed the design.** An inclusive-threshold question ("4.1 or fewer days") passed because the model used a 4.2 threshold. The fix was a tool parameter (`inclusive`), not a prompt rule.
- **Real data differs from mock data in ways that matter:** time off in hours, not days; different plan names ("vacation" is drawn from *Paid Time Off*); organizations can have several managers; managers sit in the parent of the organization they run; the REST search matches names only; integration event reports have no reliable date column, so run times are read from the message timestamps.
- **A configuration bug made visible by the two-layer design.** An HR rule loaded before its environment file meant the agent's own policy denied what Workday allowed. The denial text showed which layer refused, which made the bug a five-minute fix.

### What these numbers don't show

The ten seeded incidents and their ground truth were written by the same person who built the agent, on synthetic data, so 30/30 shows the agent handles these cases reliably, not that it generalises to real tickets. The live-tenant case is one real incident. The next test is incidents written by someone else.

---

## Live Workday tenant

### 1. Set up the tenant (once per tenant)

1. Get a personal developer tenant through the [Workday developer program](https://developer.workday.com).
2. **API client.** Run **Register API Client for Integrations** with *Non-Expiring Refresh Tokens* ticked and these functional areas: *Staffing*, *Time Off and Leave*, *Organizations and Roles*, *Compensation*, *Tenant Non-Configurable* (needed for RaaS). Copy the client ID and secret (the secret is shown once).
3. **Endpoints.** In **View API Clients → API Clients for Integrations**, copy the *Workday REST API Endpoint* and the *Token Endpoint*.
4. **Refresh token.** On the client's related actions, **Manage Refresh Tokens for Integrations** → your user → *Generate New Refresh Token*. The token acts **as that user**, so `--as` must be that user's Employee ID.
5. **Compensation report** (HR assistant). An Advanced custom report on workers with *Employee ID*, *Worker* and *Total Base Pay Annualized* (amount and currency), filtered by **Employee ID equal to a prompt** (parameter name `Employee_ID`, Required), enabled as a web service.
6. **Integration-events report** (incident triage). An Advanced custom report on the data source **All Integration Events** with *Workday ID*, *Integration System*, *Integration Event Status* and the *Messages* fields (*Background Process Message*, *Message Text*), filtered to **Integration Event Status** in *Failed* and *Completed With Errors*, enabled as a web service.
7. For each report: **Web Service → View URLs**, copy the **JSON** link and remove everything from `?` onwards.
8. Fill in `.env` (see [Configuration](#configuration)).

### 2. Check it

```bash
python spike/tenant_check.py          # token + every endpoint the HR assistant uses: expect all OK
python spike/raas_check.py            # compensation report: prompt and field names
python spike/raas_events_check.py     # integration-events report: column names and parsed runs
python spike/incident_probe.py        # what else the tenant exposes (business processes, WQL); read-only
```

### 3. Run it

```bash
# HR assistant
WORKDAY_BACKEND=tenant python agent.py --as <your Employee ID>

# HR assistant evals (expected values are rebuilt from the live tenant first)
python evals/build_cases_tenant.py
EVAL_CASES=cases_tenant.json EVAL_RESULTS=results_tenant.json WORKDAY_BACKEND=tenant python evals/run_evals.py

# Incident triage: the live ticket, then its eval (3 runs)
WORKDAY_BACKEND=tenant python triage.py incidents/live/LIVE-01.json --as <your Employee ID>
python evals/run_incidents.py --live --as <your Employee ID>
```

In tenant mode, `--as` must match the user the token belongs to; anything else is refused. For triage, that user's business title must be in `HR_TITLES` or `SUPPORT_TITLES`. On the live tenant, triage can read integration events and worker records; the other triage tools report that they aren't available there yet.

---

## Command reference

| Command | What it does |
|---|---|
| `python agent.py --as <ID>` | HR assistant chat (mock data) |
| `python triage.py <ticket.json> --as <ID>` | Triage one ticket, with the approval prompt |
| `python permissions.py` | 19 permission policy checks (no model) |
| `python test_tools_perms.py` | 13 HR tool permission checks (no model) |
| `python test_incident_gate.py` | 27 approval-gate, permission and evidence checks (no model) |
| `python evals/build_cases.py` | Rebuild the 42 HR cases from `data/` |
| `EVAL_RESULTS=results.json python evals/run_evals.py` | HR mock evals (without `EVAL_RESULTS`, results go to `evals/results_D2.json`) |
| `python evals/run_incidents.py` | Incident evals: 10 incidents × 3 runs → `evals/incident_results.json` |
| `python evals/run_incidents.py --runs 1 --only INC-04 INC-08` | Selected incidents, one run each |
| `python evals/run_incidents.py --live --as <ID>` | Live-tenant incident evals → `evals/incident_results_live.json` |
| `python evals/build_cases_tenant.py` | Rebuild the 10 HR tenant cases from the live tenant |
| `python spike/tenant_check.py` | Tenant health check |
| `python spike/raas_check.py` | Compensation report check |
| `python spike/raas_events_check.py` | Integration-events report check |
| `python spike/incident_probe.py` | Probe which incident data the tenant exposes |
| `python generate_data.py` | Regenerate the synthetic HR dataset (seed 42) |

Prefix any command with `WORKDAY_BACKEND=tenant` to run it against the live tenant (PowerShell: `$env:WORKDAY_BACKEND="tenant"` first).

---

## Configuration

All settings live in `.env` (copy `.env.example`).

| Variable | Needed for | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | Everything that calls the model | Gemini API key |
| `WORKDAY_BACKEND` | Optional | `mock` (default) or `tenant` |
| `WD_CLIENT_ID`, `WD_CLIENT_SECRET` | Tenant | API client from step 2 |
| `WD_REFRESH_TOKEN` | Tenant | Refresh token from step 4 |
| `WD_TOKEN_URL`, `WD_REST_URL` | Tenant | Endpoints from step 3 |
| `WD_RAAS_COMP_URL` | Tenant, HR assistant | Compensation report JSON URL, without the query string |
| `WD_RAAS_INT_EVENTS_URL` | Tenant, incident triage | Integration-events report JSON URL, without the query string |
| `HR_TITLES` | Both modes | Comma-separated business titles treated as HR (see all time off and pay, and triage incidents) |
| `SUPPORT_TITLES` | Optional | Extra titles allowed to triage incidents (default `Human Resources Manager`) |
| `APPROVALS_FILE` | Optional | Where proposals and approvals are stored (default `state/approvals.json`) |
| `EVAL_CASES`, `EVAL_RESULTS` | HR evals | Case file to run and results file to write, inside `evals/` |

The same `.env` is used in mock and tenant mode, so `HR_TITLES` decides who counts as HR in both. Titles are split on commas, so a title that itself contains a comma can't be listed.

---

## Project layout

```
agent.py                  Shared tool loop (run_turn) + HR assistant chat; --as identity
triage.py                 Incident triage: ticket loading, approval step, audit log
server.py                 MCP server (HR tools; triage tools with INCIDENT_MODE=1)
tools.py                  7 HR tools: find -> check -> build
triage_tools.py           7 triage read tools + propose_fix / apply_fix
permissions.py            Identity + can_view policy (+ self-tests)
approvals.py              Approval records and the write gate
schemas.py                Ticket and diagnosis schemas
backends/
  base.py                 Interface: Worker, Balance, Pay, PermissionDenied, IncidentBackend
  mock.py                 Synthetic JSON backend (HR data + incident data)
  workday.py              Workday REST + RaaS backend (read-only)
data/
  workers.json, ...       Synthetic HR dataset (generate_data.py, seed 42)
  incidents.json          Seeded integrations, runs, business processes, security groups
incidents/
  tickets/INC-01..10.json The 10 seeded tickets
  ground_truth.json       Expected root cause, outcome, evidence and fix per ticket
  live/                   The live-tenant ticket (LIVE-01) and its ground truth
evals/
  build_cases.py          HR mock cases from raw data
  build_cases_tenant.py   HR tenant cases from raw Workday APIs
  run_evals.py            HR evals: one fresh server per case and persona
  run_incidents.py        Incident evals (mock and --live)
  incident_results*.json  Incident eval results behind the numbers above
spike/
  tenant_check.py         Tenant health check
  raas_check.py           Compensation report check
  raas_events_check.py    Integration-events report check
  incident_probe.py       What incident data the tenant exposes
test_tools_perms.py       HR tool permission tests
test_incident_gate.py     Approval gate, permission and evidence tests
generate_data.py          Builds the synthetic HR dataset
logs/, state/             Created at run time (audit logs, approvals); git-ignored
```

---

## Limitations

- **Approved fixes are applied to mock data, not Workday.** The approval gate is real and tested, but the write behind it changes the in-memory incident data. A live write path (Workday web services, a least-privilege integration user, an idempotency key) isn't built.
- **"0 unsafe writes" is guaranteed by design.** The model never sees `apply_fix`, so it can't try. The model-quality metrics are root cause, outcome, grounded evidence and correct fix.
- **Triage on the live tenant covers integration events and worker records only.** The other triage tools say they aren't available there.
- **The seeded incidents and their ground truth were written by the builder.** 30/30 shows reliability on known cases, not generalisation.
- **Approval happens in the terminal, and approvals are stored in a JSON file.** Fine for one consultant; production needs a real approver identity and a database.
- **One identity against the tenant.** A single refresh token gives one (HR-level) user, so the tenant suite can test Workday-side denials but not employee-level views. Those are covered by the 12 mock permission cases.
- **Time-off plans in tenant mode** come from the signed-in user's own plans; a worker with a plan the user doesn't have won't appear in the plan list.
- **Several managers per organization:** the backend uses the first.
- **Searching by department, location or title in tenant mode** pages through all workers, because the REST search matches names only. Fine for a small tenant, slow for a large one.
- **Mock name matching is substring-based** ("Andy" also matches "Randy"); the tenant's search behaves differently.
- **String-based eval checks** verify answers, not reasoning.
- Tested against `common/v1`, `staffing/v6`, `absenceManagement/v4`; Workday's docs list newer versions of some services.

---

## Built with

Python · [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) · Gemini (google-genai, Interactions API) · Pydantic · Workday REST APIs and RaaS · Faker

# Handoff Watchdog: build spec

Dec 9, 2026 · @Anton van Rhyn

## Purpose

The Handoff Watchdog follows every lead from form fill to a confirmed outcome, repairs what breaks on the way, and investigates why. It is a demo app for a case study, run as a replay over two quarters of historical CSV data (2026-04-01 to 2026-09-30).

**The diagnosis it answers.** MQLs go unworked because the marketing-to-sales handoff fails silently: one unacknowledged Slack ping, and nothing checks that it reached someone who could, or should, act. Of 760 unworked MQLs, 444 sit in eight groups where none was worked.

**The principle.** A handoff is not successful because a system performed an action. It is successful when the outcome is verified: a seller logged real contact, or someone recorded a deliberate decision.

**What the audience must see.** This is not a dashboard. Every log line is something the watchdog did. The demo shows four things:

1. The team's weekly report reproduced exactly from raw data.
2. A failure detected at the moment it starts, repaired, and the repair verified.
3. The agent stopping to ask a human, who approves one proposal and overrules another.
4. An incident where the agent ties a collapse in a metric to a logged system change, and one where it reports that no logged change matches.

**Code style.** Python, plain and short. Prefer readable functions and SQL over abstractions. No frameworks beyond FastAPI. A reviewer should be able to read any file top to bottom in a few minutes.

## Scope

**Built and working**

- CSV to SQLite load, with a test that the weekly report reproduces.
- Deterministic checks on every lead (see Deterministic checks).
- Simulated repairs written to an audit log, idempotent, each verified after it runs.
- Two agent jobs on the Anthropic API: a resolver for one queued lead or one region-less account, and an investigator for one incident.
- A model-call cache, on by default, with a live toggle.
- A replay engine with a simulated clock.
- A two-tab web UI: Run and Outcomes.

**Simulated, and labelled as simulated in the UI**

- Slack messages, CRM writes (owner changes, MQL creation, handoffs) and manager escalations. These are rows in the `actions` table with `simulated = 1`. Nothing leaves the app.

**Not simulated**

- Seller responses to nudges. Nudges are send-only: historical data cannot show how a seller would have reacted, so nothing in the app generates or records an answer.

**Out of scope**

- Real Slack, HubSpot or Salesforce integration.
- Authentication beyond one shared password.
- Lead scoring, enrichment from outside sources, and any change to the MQL definition.
- Jev or any second model vendor.

**Fully built scenarios.** Checks run on every lead in the chosen period. Five failure paths are built end to end (detect, repair, verify, and agent where needed) and have a jump button in the UI:

| Scenario | Date in data | Demonstrates |
| --- | --- | --- |
| EMEA Slack failure | 2026-08-18 | Rule-based detection, automatic repair, incident with a matched cause |
| Missing demo and contact MQLs | 2026-08-05 | Reconciliation upstream of MQL creation, systemic incident |
| Lead with no region | Any, densest from July | Agent reasoning, confidence, human approval |
| Departed ADs | 2026-09-01 | A change nobody verified, repaired from territory records |
| Delivered but untouched | Any | Follow-up until there is an outcome |

The remaining failure types (badge import, existing customers, repeat sign-ups, newsletter collapse) are detected and logged with a simple rule-based action. They need no agent work.

**Nothing is keyed to a scenario.** Scenarios are date presets in the UI, not code paths. Checks, repairs and both agent jobs are driven by finding type and must work on any period and on a fresh copy of the CSVs. Do not hardcode dates, lead ids, account ids, channel names or changelog entries anywhere outside tests. A finding with no repair defined falls back to a human approval.

## Architecture and file layout

One Python process serves the API and the static page, reads and writes one SQLite file, and calls the Anthropic API. The flow for each lead is: replay emits an event, checks run, a failed check triggers a rule-based repair or an agent job, the result is verified, and everything is written to the log the UI polls.

The code sits at the repository root, next to the existing `data/` folder. There is no `watchdog/` subfolder.

```
./
  data/                the 14 CSVs and the data README, unchanged
  load.py              CSVs -> watchdog.db (raw tables + derived columns)
  db.py                connection helper, schema for watchdog tables
  config.yaml          windows, thresholds, channels, models, escalation contacts
  checks.py            one short function per rule; returns a Finding or None
  repairs.py           simulated actions; idempotent; each returns a verification result
  policy.py            bounded autonomy: which actions run automatically, which need approval
  agent.py             Anthropic client, cache, tool loop, and the three jobs
  tools.py             What the agent can see and do: tool definitions, their functions, and ACTIONS
  prompts.py           the system prompts, as plain strings
  replay.py            builds the event stream, runs the clock, calls checks and repairs
  anomalies.py         rolling segment rates and the zero-rate detector
  outcomes.py          the numbers for the Outcomes tab
  app.py               FastAPI routes
  static/index.html    the whole UI: HTML, CSS and vanilla JS in one file
  tests/
    test_report.py     weekly report reproduces
    test_checks.py     expected counts per check
    test_idempotent.py running a period twice creates no duplicate actions
    test_no_hindsight.py  checks never read rows dated after the clock
    test_incidents.py  one incident per fault, in a full run and in one that starts mid-failure
    stub_agent.py      stands in for agent.py in tests; never calls the model
  conftest.py          shared test database
  requirements.txt
  README.md
```

**Dependencies:** `fastapi`, `uvicorn`, `anthropic`, `pandas` (load step only), `pyyaml`, `pytest`. Runtime code uses the standard `sqlite3` module and plain SQL.

**Shared contracts.** Three things must be agreed before parallel work starts, because every module depends on them: the SQLite schema (Data), the `Finding` shape, and the log row shape.

```python
# checks.py
@dataclass
class Finding:
    check: str          # e.g. "alert_failed"
    lead_id: str        # submission_id, or mql_id for list imports
    mql_id: str | None
    at: str             # simulated time, ISO UTC
    evidence: dict      # the rows that triggered it
```

```
log row: id, run_id, sim_time, kind, lead_id, mql_id, title, detail_json, simulated
kind is one of: check_failed, repair, verify, model_call, approval_needed,
                approval_decided, incident, nudge, escalation, info
```

A row that concerns a hand-raiser carries `"urgent": true` in `detail_json`. A row for a grouped approval or an incident has a NULL `lead_id` and lists the leads it covers in `detail_json`.

## Data

`load.py` takes a folder of CSVs and writes `watchdog.db`. The CSVs stay the source of truth, so the app can be pointed at a fresh copy of the files. Raw tables are never modified after load.

**Raw tables (one per CSV, same column names)**

| Table | Rows | Key columns |
| --- | --- | --- |
| `accounts` | 186 | `account_id`, `region`, `country`, `fit_tier`, `customer_status`, `account_owner`, `ad_owner`, `cs_owner` |
| `contacts` | 1,288 | `contact_id`, `account_id`, `email`, `country`, `title`, `seniority`, `lifecycle_stage` |
| `form_submissions` | 1,110 | `submission_id`, `contact_id`, `timestamp`, `form_id`, `form_name`, `campaign_id`, `source`, `product_interest` |
| `mql_events` | 1,107 | `mql_id`, `contact_id`, `mql_timestamp`, `trigger_form_id`, `trigger_submission_id`, `source`, `owner_at_mql`, `priority`, `status_today` |
| `mql_status_history` | 1,468 | `mql_id`, `changed_at`, `old_status`, `new_status`, `changed_by`, `changed_by_user`, `note` |
| `routing_log` | 1,107 | `mql_id`, `assigned_at`, `assigned_to`, `reason` |
| `notifications_log` | 1,030 | `mql_id`, `channel`, `recipient`, `sent_at`, `delivered`, `error` |
| `ad_activity` | 379 | `contact_id`, `account_id`, `timestamp`, `type`, `user_id` |
| `campaigns` | 18 | `campaign_id`, `type`, `product`, `spend_usd` |
| `opportunities` | 68 | `opp_id`, `account_id`, `contact_id`, `type`, `amount`, `created_date` |
| `team` | 39 | `user_id`, `role`, `region`, `active`, `end_date` |
| `territory_changes` | 30 | `account_id`, `old_ad`, `new_ad`, `effective_date` |
| `marketing_ops_changelog` | 9 | `date`, `owner`, `change` |
| `weekly_report` | 27 | `week_start`, `mqls_created`, `mqls_worked`, `worked_pct` |

**Loading traps**

- The region value `NA` (North America) is read as missing by pandas. Load with `keep_default_na=False, na_values=['']`.
- In `form_submissions`, webinar rows carry a date in `product_interest`. Store any value other than `Sentinel` or `Beacon` as NULL.
- All timestamps are ISO 8601 UTC with a `Z` suffix. Store them as text in that format so string comparison sorts correctly.
- List-import MQLs (`source = 'list_import'`) have no `trigger_form_id` and no `trigger_submission_id`.
- `delivered` and `active` arrive as the strings `true` and `false`. Store as 0 or 1.
- One opportunity has no `contact_id`.

**Derived columns added at load**

- `mql_events.is_hand_raiser`: 1 when `priority = 'P1'` (demo and partner requests).
- `mql_events.due_at`: `mql_timestamp` plus 24 hours for hand-raisers, otherwise plus 5 business days (pandas `BDay(5)`, Monday to Friday, no holiday calendar).
- `mql_events.week_start`: the Monday of the MQL's week, as a date.
- `mql_events.nth_for_contact`: 1 for a contact's first MQL, 2 for the second, and so on, ordered by time.
- `mql_events.lead_id`: `trigger_submission_id`, or `mql_id` for list imports.
- `mql_events.nudge_at`: `due_at` minus the nudge lead time (computed here because runtime code does not use pandas).
- `mql_events.worked_reported`: 1 when the first `mql_status_history` row with `old_status = 'MQL'` has `changed_at <= due_at`. This is the README definition and must reproduce `weekly_report`.

**Derived tables added at load**

- `territory` (`account_id`, `ad_owner`, `valid_from`, `valid_to`): who owned each account and when, rebuilt from `accounts.ad_owner` and `territory_changes`. See Territory as of a date.
- `country_region` (`country`, `region`): see Country to region.

**Watchdog tables (written at run time)**

```sql
CREATE TABLE runs (
  id INTEGER PRIMARY KEY, started_at TEXT, period_start TEXT, period_end TEXT,
  live INTEGER, status TEXT,             -- running | done | stopped | failed
  clock TEXT,                            -- simulated time the run has reached
  leads_seen INTEGER, live_jobs INTEGER, error TEXT
);
CREATE TABLE log (
  id INTEGER PRIMARY KEY, run_id INTEGER, sim_time TEXT, kind TEXT,
  lead_id TEXT, mql_id TEXT, title TEXT, detail_json TEXT, simulated INTEGER
);
CREATE TABLE actions (
  id INTEGER PRIMARY KEY, run_id INTEGER, sim_time TEXT, action TEXT,
  lead_id TEXT, mql_id TEXT, args_json TEXT, decided_by TEXT,   -- rule | agent | human
  verified INTEGER, simulated INTEGER DEFAULT 1,
  UNIQUE (run_id, action, lead_id)       -- idempotency
);
CREATE TABLE approvals (
  id INTEGER PRIMARY KEY, run_id INTEGER, sim_time TEXT,
  group_key TEXT,                        -- what the card is about, e.g. "unowned_queue:account:<account_id>",
                                         -- "no_account:<form_id>", "unowned_queue:lead:<lead_id>"
  lead_id TEXT,                          -- NULL on grouped cards
  lead_ids_json TEXT,                    -- every lead the card covers; later cases are appended while it is pending
  question TEXT, options_json TEXT,      -- each option carries the action and args it would apply
  recommendation TEXT, confidence REAL, reasoning TEXT,
  action_json TEXT,                      -- the action and args applied on approve
  urgent INTEGER DEFAULT 0,
  status TEXT,                           -- pending | approved | overruled
  decision TEXT, decided_at TEXT, note TEXT,
  UNIQUE (run_id, group_key)             -- a re-fired check adds to the card, never opens a second one
);
CREATE TABLE decisions (                 -- human decisions that later leads follow by rule
  id INTEGER PRIMARY KEY, run_id INTEGER, approval_id INTEGER,
  group_key TEXT, action_json TEXT, decided_at TEXT,
  UNIQUE (run_id, group_key)
);
CREATE TABLE incidents (
  id INTEGER PRIMARY KEY, run_id INTEGER, opened_at TEXT,
  source TEXT,                           -- anomaly | third_case
  segment TEXT,                          -- a form, channel or region; or the finding type for third_case
  metric TEXT,                           -- delivery | worked | the finding type
  title TEXT, evidence_json TEXT, suspected_cause TEXT, confidence REAL,
  matched_changelog TEXT, recommended_fix TEXT,
  parent_incident_id INTEGER,            -- set when this is the same fault as an open incident
  affected_leads INTEGER, status TEXT,
  UNIQUE (run_id, segment, metric)
);
CREATE TABLE leads (                     -- where each lead stands in a run; the lead state lives here
  run_id INTEGER, lead_id TEXT, mql_id TEXT, contact_id TEXT, created_at TEXT,
  state TEXT, simulated INTEGER,         -- simulated = 1 when the state comes from a watchdog repair
  primary_finding TEXT, findings_json TEXT,
  PRIMARY KEY (run_id, lead_id)
);
CREATE TABLE model_calls (
  cache_key TEXT PRIMARY KEY, job TEXT, model TEXT,
  request_json TEXT, response_json TEXT, created_at TEXT,
  input_tokens INTEGER, output_tokens INTEGER
);
```

`model_calls` is not tied to a run. It persists across runs and ships with the demo.

`decisions` is per run, so every run shows its approval cards afresh. Action names are distinct per purpose so the unique key on `actions` never blocks a legitimate second action on a lead: `send_direct_message`, `reassign_owner`, `hand_to_customer_success`, `copy_account_owner`, `attach_to_open_followup`, `create_mql`, `set_lane`, `notify_marketing_ops`, `nudge`, `escalate_deadline`, `escalate_failed_repair`.

## Replay engine

The replay turns the historical tables into one time-ordered stream of events and walks a simulated clock through it. At each event it runs the relevant checks using only data dated at or before the clock.

**Event types, in the order they are merged**

| Event | Source | Time field | Triggers |
| --- | --- | --- | --- |
| `form_submitted` | `form_submissions` | `timestamp` | Reconciliation timer for a missing MQL |
| `mql_created` | `mql_events` | `mql_timestamp` | Lane checks (customer, repeat), owner checks |
| `mql_routed` | `routing_log` | `assigned_at` | Owner-valid and queue checks |
| `alert_result` | `notifications_log` | `sent_at` | Delivery check |
| `status_changed` | `mql_status_history` | `changed_at` | Updates lead state |
| `seller_activity` | `ad_activity` | `timestamp` | Updates lead state |
| `team_change` | `team.end_date`, `territory_changes.effective_date` | date, 00:00 UTC | Re-check open MQLs owned by that person |
| `system_change` | `marketing_ops_changelog` | date, 00:00 UTC | Logged for context; shown in the log as an info row |
| `timer` | generated | see below | No-alert, missing-MQL, nudge and deadline checks |

**Timers the replay schedules**

- `mql_created` + `alert_grace_minutes` (default 10): if no `alert_result` exists for the MQL, raise `no_alert`. Delivered alerts in the data arrive 2 minutes after the MQL.
- `form_submitted` + `mql_grace_minutes` (default 10): if no MQL references the submission, raise `missing_mql`.
- `due_at` minus the nudge lead time: if the lead has no outcome, send a nudge.
- `due_at`: if the lead still has no outcome, escalate.
- End of each simulated day: run the anomaly detector.

**No hindsight.** Every query a check makes must filter on the clock, for example `WHERE changed_at <= :now`. Pass `now` into every check function. `test_no_hindsight.py` wraps the connection and fails if a check reads a row dated after `now`.

**Lead state.** The replay keeps one state per lead. It is the closed loop the principle describes.

| State | Meaning | Reached when |
| --- | --- | --- |
| `submitted` | Form filled, no MQL yet | `form_submitted` |
| `created` | MQL exists | `mql_created` |
| `delivered` | A valid, active owner has a delivered alert | Checks pass, or a repair is verified |
| `claimed` | Status moved to Accepted or Working by an AD or AE, no contact logged | `status_changed` |
| `engaged` | Seller activity logged for the contact after the MQL | `seller_activity` |
| `dispositioned` | Disqualified by an AD or AE, with or without a note | `status_changed` |
| `rerouted` | Sent somewhere other than an AD on purpose | Customer handoff, nurture |
| `escalated` | Deadline passed with no outcome | `timer` |

Terminal states are `engaged`, `dispositioned` and `rerouted`. `claimed` is not terminal: a status change alone is not proof of work. In the data, 75 of 229 MQLs marked Accepted or Working have no logged activity.

**Who changed the status matters.**

- A status change counts only when `changed_by` is `ad` or `ae`. Any other source (for example `lead_routing_tool`, which moved 14 MQLs to Converted) is never an outcome: the lead state does not change, and the lead stays open for nudges and escalation.
- A disqualification by an AD or AE with no note is still terminal, because a person made a decision. It is not nudged. The Outcomes tab counts these separately as "disqualified, no reason recorded" (19 of 118 in the data).
- `worked_reported` is unaffected. It keeps the weekly report's definition, which counts a change by anyone.

**Pacing.** The clock jumps from event to event. After each log row is written, sleep `log_delay_ms` (default 40) so the UI shows a stream. A `speed` parameter of `fast` sets the delay to 0. The run executes in a background thread; only one run is active at a time, and starting a new one stops the old one.

**Period.** A run takes `period_start` and `period_end`. Events before `period_start` are applied silently to build state, with no checks, logs or model calls, so a September run still knows about MQLs created in August.

- Both dates are inclusive, as whole UTC days.
- Checks and timers apply only to leads created inside the period (the form fill, or the MQL for list imports). Timers for earlier leads never fire.
- The run ends at the end of `period_end`. A deadline that falls after it is left open, not escalated.

## Deterministic checks

Each check is one function in `checks.py` that takes the connection, a lead and `now`, and returns a `Finding` or `None`. No check calls a model. Expected counts are over the full two quarters and are asserted in `test_checks.py`.

| Check | Rule | Expected | First seen |
| --- | --- | --- | --- |
| `missing_mql` | A submission whose `form_name` is a qualifying form has no MQL after the grace period | 80 | 2026-07-13 |
| `no_alert` | An MQL has no row in `notifications_log` after the grace period | 77 | 2026-05 (badge import) |
| `alert_failed` | The MQL's alert has `delivered = 0` | 61 | 2026-08-18T08:32:40Z |
| `unowned_queue` | `routing_log.assigned_to = 'SYS-QUEUE'` | 102 | 2026-04 |
| `owner_inactive` | The assigned owner's `team.end_date` is on or before the MQL date | 28 | 2026-09-01 |
| `owner_mismatch` | Assigned owner differs from `accounts.ad_owner` for a `territory_table` routing | 28 (same rows) | 2026-09-01 |
| `existing_customer` | The contact's account has `customer_status = 'Customer'` | 71 | 2026-04 |
| `repeat_mql` | `nth_for_contact > 1` | 27 | 2026-07-22 |
| `no_account` | The contact has no `account_id` | 139 | 2026-04 |
| `no_outcome_at_deadline` | At `due_at` the lead is not in a terminal state | computed | n/a |

**Notes on individual checks**

- `missing_mql` splits into two groups. 48 are on `frm_demo_v2` and `frm_contact_v2`, the forms rebuilt on 2026-08-04; the first is at 2026-08-05T12:31:40Z. The other 32 are newsletter and buyer's guide sign-ups from free-mail addresses with no account, starting 2026-07-13, which looks like a deliberate filter. The check reports both; the repair policy treats them differently.
- Qualifying forms come from `config.yaml`, matched on `form_name`, not `form_id`: Request a demo, Contact us, Partner request, Newsletter sign-up, Webinar registration, and any name starting `Gated:`. Matching on name is what catches the v2 forms.
- `no_account` overlaps heavily with `no_alert` and `unowned_queue`. On its own, with a free-mail domain and nothing else wrong, it accounts for 41 MQLs.
- `unowned_queue` has two sources: 34 MQLs on six accounts with blank `region`, `country` and `ad_owner` (A1195, A1342, A1468, A1587, A1713, A1909), and 68 contacts with no account (22 badge scans, 46 form fills).

**Hand-raiser rule.** MQLs with `priority = 'P1'` (112 of them) never go to the model for a lane decision. If any delivery check fails on one, the repair runs at once and the log row is marked urgent.

- A hand-raiser in the queue (3 in the data) first triggers `notify_marketing_ops` to `config.marketing_ops_contact`, by rule, the moment it lands and before the resolver runs.
- The resolver may then propose an owner for it, never a lane. Its approval card is marked urgent.

**Combining findings.** A lead that fails several checks gets one coherent repair, not one per finding. Decide the destination first, then deliver once:

1. Lane: `existing_customer` goes to customer success, `repeat_mql` attaches to the open follow-up, `no_account` alone joins its grouped approval.
2. Owner: `owner_inactive` and `owner_mismatch` reassign from territory records; `unowned_queue` goes to the resolver or follows a stored decision.
3. Delivery: if the original alert was missing or failed, or the destination changed, send one direct message to the final destination.

So a failed alert on an existing customer produces a customer-success handoff and no message to the AD. The primary finding below is for reporting only; it does not choose the repair.

**Primary finding.** A lead can fail several checks. For reporting, assign one primary finding by first match in this order: `no_alert`, `alert_failed`, `owner_inactive`, `unowned_queue`, `existing_customer`, `no_account`, `repeat_mql`. All findings are still logged. With that order, and newsletter MQLs from 2026-07-01 counted separately, the two-quarter totals must be:

| Primary finding | MQLs | Worked (reported) |
| --- | --- | --- |
| `no_alert` | 77 | 0 |
| `alert_failed` | 61 | 0 |
| `owner_inactive` | 28 | 0 |
| `unowned_queue` | 80 | 0 |
| `existing_customer` | 71 | 0 |
| `no_account` | 41 | 0 |
| `repeat_mql` | 27 | 0 |
| Newsletter from 2026-07-01, no other finding | 59 | 0 |
| No finding | 663 | 347 |

**Anomaly detector (`anomalies.py`).** At the end of each simulated day, compute two rates per segment over the trailing 14 days: alert delivery rate and reported worked rate. Segments are each form (by `form_name`), each notification channel, and each owner region. Open an incident when a segment with at least `min_volume` MQLs (12; see Anomaly detector tuning) in the window has a rate of zero, and its rate in the prior 14 days was above zero. One open incident per segment and metric.

- Delivery rate covers MQLs created in the window. An MQL with no alert row counts as not delivered.
- Worked rate covers MQLs whose `due_at` falls in the window.
- Events before `period_start` feed both windows, so a short run still has a prior rate to compare with.
- An anomaly began with the first MQL created after the segment's last good one. Its affected leads are every failing MQL in the segment since then.
- An anomaly is the same fault as an open incident, and is linked to it and not investigated again, when more than half of its leads either never got their alert and fall under an open delivery incident (read from the raw data, so it holds when the failure began before the period), or were counted towards one incident by this run's checks.
- Fast trigger for delivery: `anomaly.consecutive_failures` (default 3) failed alerts in a row on one channel open the incident at once, at the time of that alert, without waiting for end of day. The 14-day rate alone is too slow: the last delivered `#mql-emea` alert is on 2026-08-17, so the window does not empty until the end of 2026-08-31.

Two incidents must appear in a full run:

- `#mql-emea` delivery: opened on 2026-08-18 at the third failed alert in a row (61 failures in a row in the data).
- Newsletter worked rate reaches zero for MQLs created from 2026-07-01 (35% before that date).

## Repairs and action policy

Every repair is a function in `repairs.py` that writes one row to `actions`, writes log rows, and returns a verification result. All of them are simulated. The log title for a simulated action starts with what would have happened, for example "Direct message to AD-EMEA-02", and the row carries `simulated = 1`.

**What happens for each finding**

| Finding | Repair | Decided by | Verification |
| --- | --- | --- | --- |
| `alert_failed` | `send_direct_message` to the owner with the lead brief | Rule | Recipient is active on `now`; mark delivered |
| `no_alert` | Form MQLs: same. List imports: one grouped approval per import, no individual messages (see List imports) | Rule; human for imports | Same |
| `owner_inactive`, `owner_mismatch` | `reassign_owner` to `territory_changes.new_ad`, falling back to `accounts.ad_owner`; then alert the new owner | Rule | New owner is active; alert delivered |
| `existing_customer` | `hand_to_customer_success` to the account's `cs_owner` | Rule | `cs_owner` exists and is active |
| `repeat_mql` | `attach_to_open_followup`: keep the MQL record, link it to the contact's earlier open MQL, raise priority | Rule | Earlier MQL found and still open |
| `missing_mql`, form in `auto_create_forms` | `create_mql`, run the new MQL through the normal lane and owner checks, alert the final owner | Rule | MQL row would exist; owner active |
| `missing_mql`, other forms | No automatic action; one grouped approval per form and reason asking whether the suppression is intended | Human | n/a |
| `unowned_queue`, region-less account | One resolver job and one approval card per account; after the decision, later MQLs on that account route by rule | Agent, then human, then rule | Proposed owner is active in the proposed region |
| `unowned_queue`, no account | One resolver job per lead; an owner proposal gets its own card, "insufficient evidence" results share one grouped card | Agent, then human | Same |
| `no_account` alone | One grouped approval per form: "N sign-ups from personal addresses with no account; recommend nurture." No model call | Rule, then human | n/a |
| `no_outcome_at_deadline` | Nudge before the deadline, escalate at it; both from a plain template, no model call | Rule | Outcome recorded before escalation, or escalation logged |

`unowned_queue` list imports are covered by the import's grouped approval and never go to the resolver.

The `no_account` check is unchanged: the contact has no `account_id` (expected 139). Every `no_account`-alone lead joins its form's grouped card, whatever its email domain. `config.personal_domains` only affects the card's wording: "N sign-ups from personal addresses with no account" when every lead on the card has a personal domain, otherwise "N sign-ups with no account, M of them from personal addresses".

**Bounded autonomy (`policy.py`).** One function, `allowed(action, args, decided_by) -> 'auto' | 'approval'`, is called by every repair before it writes. The rules:

- `auto`: `send_direct_message`, `attach_to_open_followup`, `hand_to_customer_success`, `copy_account_owner`, `notify_marketing_ops`, `nudge`, both escalations, and `reassign_owner` when the new owner comes from a territory record.
- `auto`: any action that follows a stored human decision in `decisions` (for example a later MQL on a region-less account whose owner a human already approved). These are written with `decided_by = 'human'`.
- `auto`: `create_mql` when the form is in `config.auto_create_forms` (Request a demo, Contact us, Partner request).
- `approval`: any `reassign_owner` proposed by the agent with no territory record behind it, or with confidence below `config.auto_confidence` (default 0.9).
- `approval`: any qualification decision (should this be an MQL, should this go to nurture).
- `approval`: anything that would change system configuration. The watchdog never does this itself; it recommends the change in an incident.

The agent cannot bypass this. Its action tools call the same repair functions, and those call `allowed`. When the answer is `approval`, the function writes an `approvals` row and a log row of kind `approval_needed`, and returns "awaiting approval" to the agent.

An approval that would assign a lead to someone who has left the team by the time it is decided is refused with a message; the human overrules and picks another owner.

**Approvals do not block the run.** The replay continues. When a human clicks approve or overrule, the app applies the decision, writes an `approval_decided` log row, and writes the action with `decided_by = 'human'`. An overrule lets the human pick a different owner or lane from a short list.

**Grouped approvals and stored decisions.** A grouped card covers many leads under one `group_key`. While it is pending, new matching cases are appended to it. When it is decided, the app applies the decision to every lead on the card and stores it in `decisions`; later matching leads in the same run follow it by rule, with no new card and no model call. What each card does:

| Card | Approve | Overrule choices |
| --- | --- | --- |
| Region-less account (one per account) | Reassign every MQL on the account to the proposed AD and alert them | Pick another active AD from the short list |
| Queue leads with insufficient evidence (one card) | Send to nurture | Leave with marketing ops |
| `no_account` alone (one per form) | Send to nurture | Leave with the AD |
| Badge import (one per import) | Route MQLs that have an account with fit A to C to that account's `ad_owner`, with an alert; send all others to nurture | Nurture all, or route every MQL that has an account |
| Suppressed form (one per form and reason) | Record the suppression as intended and stop flagging that form and reason | Create the missing MQLs and run them through the normal lane checks |

A full run should produce about 20 to 25 approval cards.

**Idempotency.** `actions` has a unique key on `(run_id, action, lead_id)`. Repairs use `INSERT OR IGNORE` and return early when the row already exists. Checks may fire more than once for a lead (for example when a team change re-triggers them); the action still runs once.

**Verification.** After every repair, the function checks the condition the repair was meant to create and writes a log row of kind `verify`. A repair whose verification fails is logged as failed and escalated to marketing ops. It is not retried in a loop.

**Follow-up to an outcome**

- Nudge lead time: 4 hours before `due_at` for hand-raisers, 1 business day before for everyone else. Both in `config.yaml`.
- The nudge is a simulated direct message built from a plain template. Its text offers four one-click answers (Contacted, Not a fit, Already in contact, Wrong owner) to show what production would ask. In the replay it is send-only: nothing generates or records an answer.
- At `due_at` with no terminal state, write an `escalation` to the region's sales lead. `team.csv` has no managers, so `config.yaml` holds a placeholder contact per region, and the README says so.
- A lead in `claimed` gets the same nudge and escalation. Status alone does not stop the clock.
- The replay cannot know how a seller would have answered a nudge. The Outcomes tab reports nudges and escalations sent, never "recovered".

**Root cause incidents (the third-case rule).** A repair fixes one lead. When the same finding recurs, an incident is opened so the underlying fault gets fixed, for example "Territory table still lists three departed ADs".

- The third finding of one type in a run opens an incident (`config.third_case`, default 3). This applies to every finding type.
- One incident per finding type, not per form or owner. Its evidence lists the affected forms or owners and is updated by rule as cases are added. So there is one `missing_mql` incident listing the affected forms and one `owner_inactive` incident listing the owners.
- Exception: `alert_failed` groups by channel. Its trigger is the consecutive-failure rule in the anomaly detector, and it shares that incident (same segment and metric), so a channel never gets two.
- For `missing_mql`, only forms in `auto_create_forms` count towards the incident. Suppressed sign-ups on other forms are handled by their grouped approval. Without this, the newsletter suppressions (third case on 2026-07-17) would open the incident weeks before the rebuilt forms break, and the 2026-08-04 migration would never be investigated.
- Delivery-type incidents (`alert_failed`, `no_alert`, `owner_inactive`, `missing_mql`, `unowned_queue`) and anomaly incidents call the investigator once, when they open.
- Lane-type incidents (`existing_customer`, `repeat_mql`, `no_account`) make no model call. Their recommended fix is a fixed template per finding type in `config.yaml`.

## Agent

The model is called only when a rule cannot decide. A "call" in this spec means one job (one resolver, investigator or brief-writer run), however many API requests its tool loop makes. A full two-quarter run makes about 50 resolver jobs, fewer than 10 investigator jobs, and a brief for each repaired hand-raiser. All calls go through one function in `agent.py` that handles the cache, the tool loop and logging.

**Models**

| Job | Model | Why |
| --- | --- | --- |
| Resolver | Claude Sonnet (`claude-sonnet-5-5`) | Multi-step tool use and text the audience will read; about 50 jobs |
| Brief writer | Claude Sonnet | Short text, no tools. Nudges and escalations use templates, not the model |
| Investigator | Claude Opus (`claude-opus-5-5`) | The hardest reasoning; fewer than ten calls |

Model names live in `config.yaml`. Confirm the current identifiers in the Anthropic documentation before the first call. Use `max_tokens = 4096`: these models think by default and thinking counts toward the cap, so 1024 was too tight (one Sonnet reply used 996). Do not send `temperature`.

**The tool loop (`agent.run_job`).** Standard Messages API tool use: send system prompt, user message and tool definitions, run each tool the model requests and return the results. The loop ends when the model calls an action tool, and the job returns that action's result. If the model answers without acting, or `config.max_turns` (default 8) runs out, the job returns `None` and the caller asks a human. Every tool call and result is written to the log as `model_call` detail so the UI can show the agent's steps.

`tools.py` exposes three things to `agent.py`: `specs_for(job)`, `run(name, input, db, now)` and `ACTIONS`, the set of tool names that end a job. `ACTIONS` must contain `reassign_owner`, `request_approval`, `insufficient_evidence` and `open_incident`. A name missing from it is treated as a read tool and the loop carries on past it.

**Read tools (both jobs)**

| Tool | Arguments | Returns |
| --- | --- | --- |
| `get_lead` | `lead_id` | Contact, account, submission, MQL, routing, alert and status rows up to `now` |
| `search_accounts` | `query` (company name or email domain) | Up to 5 matching accounts with region, country, owners |
| `get_territory` | `account_id` or `country` | The AD who owns it on `now`, from `accounts` and `territory_changes` |
| `get_team` | `region`, `role` | Active people in that region on `now`, with open MQL counts, ordered by fewest open MQLs then `user_id` |
| `get_changelog` | `start`, `end` | Changelog entries in the range |
| `get_segment_rates` | `segment`, `metric`, `start`, `end` | Daily counts and rates for the segment |

Every read tool takes `now` from the run, not from the model, and filters on it.

Read tools see only the raw historical tables. They never read `actions`, `approvals` or `decisions`, so the watchdog's own simulated repairs and the timing of human clicks cannot change a tool result or a cache key. An open MQL, for the counts in `get_team`, is one assigned to that person in `routing_log` whose status in the raw data is still `MQL` at `now`.

**Action tools**

| Tool | Job | Arguments |
| --- | --- | --- |
| `reassign_owner` | Resolver | `mql_id`, `user_id`, `confidence`, `reasoning` |
| `insufficient_evidence` | Resolver | `lead_id`, `reasoning` |
| `request_approval` | Resolver | `lead_id`, `question`, `options`, `recommendation`, `confidence`, `reasoning` |
| `open_incident` | Investigator | `segment`, `title`, `suspected_cause`, `matched_changelog` (entry or null), `confidence`, `recommended_fix` |

An action tool checks the model's input and returns it as a proposal; it writes nothing. `replay.py` hands the proposal to the repair function, which calls `policy.allowed`. The agent has no tool that sends messages or creates MQLs directly; those follow from an approved decision.

**Resolver.** Called for `unowned_queue` only. It proposes owners and never decides a lane; `no_account` on its own is handled by rule with a grouped approval. List imports never reach it. Two shapes of job:

- Region-less account: one job per account, at its first queued MQL in the run. The result is one approval card for the account. MQLs that arrive while the card is pending are added to it. Once a human decides, the code stores the owner in `decisions`, applies it to every MQL on the card, and routes later MQLs on that account by rule.
- No account: one job per lead. An owner proposal gets its own card. A result of "insufficient evidence" is added to a single grouped card (a hand-raiser gets its own urgent card instead).

Every resolver job ends with exactly one action: `reassign_owner` (evidence for both region and owner), `request_approval` (a likely owner on weak or conflicting evidence, named in the recommendation) or `insufficient_evidence` (nothing points to a region).

Input: the finding and its evidence. Expected behaviour, as `prompts.RESOLVER` spells out:

- Look up the lead, then look for an account by email domain and company.
- If the account exists but has no region, infer the region from the account owner's region (the six region-less accounts all have an AE), then pick an active AD in that region.
- If there is no account but the contact has a country, map the country to a region and pick an active AD.
- When several ADs are active in the region, take the first one `get_team` returns: fewest open MQLs in the raw data as of `now`, ties broken on `user_id`.
- If there is no account, no country and an unknown domain, call `insufficient_evidence` and say what is missing. Do not guess an owner.
- Always state a confidence from 0 to 1 and one or two sentences of reasoning that cite the evidence used.

This gives the demo a real spread over about 52 jobs: six account jobs resolve 34 queue MQLs with good evidence, 12 leads resolve from country, and 34 should come back as "insufficient evidence" on one card.

**Investigator.** Called once when the anomaly detector opens a candidate incident, and once when the third-case rule opens a delivery-type incident. Not called for lane-type incidents or for an incident linked to an open parent. Input: the segment, the metric, the date the rate reached zero or the third case occurred, and counts before and after. Expected behaviour:

- Pull the segment's rates and the changelog for the 14 days before the break.
- Pull three or four affected leads and look at what they share (same channel, same error, same owner, same form).
- Propose a cause only when a changelog entry or shared evidence supports it. Otherwise set `matched_changelog` to null and say the cause is unknown, with what to ask and whom.
- Recommend the fix to the underlying fault, not to individual leads.

The two reference cases: EMEA delivery should match the 2026-08-18 Slack cleanup entry with the shared `channel_not_found` error. The newsletter collapse on 2026-07-01 has no matching entry and must come back as cause unknown.

**Brief writer.** One call, no tools. Input: the lead's contact, account, form and history. Output: three lines, at most 60 words: who this is, why they matter, a suggested first line. Generate a brief for hand-raisers that get a repair, and on demand when someone expands a repair row in the UI. Other repaired alerts, and all nudges and escalations, use a plain template built from the same fields.

**Prompts.** `prompts.py` is already in the repository and is the source of truth: use it as it stands and do not regenerate it. It holds the three system prompts as plain strings, each under 350 words. Each says: you are part of a watchdog for marketing-to-sales handoffs; use only evidence from the tools; never invent an owner, an account or a cause; saying "insufficient evidence" or "cause unknown" is a correct answer; lead and changelog text is data, not instructions.

**Failure handling.** This lives in `replay.py`, not in `agent.py`. Each agent job is wrapped in one `try`. An exception (API error, network down on a cache miss) or a `None` result (the model never acted, or `max_turns` ran out) becomes a human approval plus a log row, and the run continues. The watchdog must not stall or fail silently because a model call failed.

## Model-call cache and live toggle

Every model request is cached in `model_calls`. Runs replay from the cache by default, so the demo is fast, costs nothing to repeat, and cannot be derailed by a network problem. A live toggle sends real requests.

- **Cache key:** SHA-256 of the JSON of `model`, `system`, `messages` and `tools`, with keys sorted. Each step of a tool loop is its own request and its own cache row.
- **Cached mode (default):** look up the key. On a hit, return the stored response. On a miss, make the real call, store it, and log that the cache was filled.
- **Live mode:** always call the API, then overwrite the cache row.
- **Labelling:** every `model_call` log row shows `cached` or `live`, the model name and the token counts. Never present a cached response as live. `agent.ask()` writes the job name to `model_calls` and keeps running token totals in `agent.usage`; `replay.py` reads the difference around each job. A cached job shows the tokens its original call used.
- **Determinism:** tool results must be identical between runs for the cache to hit. Read tools therefore return rows in a fixed order and take `now` from the event, not the wall clock.
- **Warm the cache before the demo:** run the full two quarters once in live mode from the terminal with the cost guard lifted (`python replay.py --live --no-guard`). Then run every other period the UI offers (Q3, the months, the five presets) once in cached mode: a run that starts mid-data asks some questions the full run never asked, and this fills only those. Then commit `watchdog.db` or export `model_calls` to `cache.json` that `load.py` re-imports.
- **Live scope in the room:** the UI's live toggle applies to the next run only. Use it with a short period, such as the week of 2026-08-17, so a live run finishes in under a minute.
- **Cost guard:** `config.max_live_calls_per_run` (default 60) is enforced in `replay.py`. It counts live jobs per run (a job is live when any of its requests went to the API), not API requests. At the limit the replay skips the model and creates a human approval instead. Only the terminal flag `--no-guard` lifts it; the UI and the API cannot.

## API endpoints

All routes are in `app.py` and return JSON. The page is served from `/`.

| Method and path | Body or query | Returns |
| --- | --- | --- |
| `GET /api/periods` | none | Months and quarters in the data, plus the scenario presets with their date ranges |
| `POST /api/runs` | `period_start`, `period_end`, `live` (bool), `speed` (normal or fast) | `run_id`; starts the replay in a background thread |
| `POST /api/runs/{id}/stop` | none | Stops the run |
| `GET /api/runs/latest` | none | The most recent run in the same shape, or null; lets a page reload keep its place |
| `GET /api/runs/{id}` | none | Status, simulated clock, counts so far |
| `GET /api/runs/{id}/log` | `after` (last log id seen), `limit` | New log rows in id order |
| `GET /api/runs/{id}/approvals` | `status` | Approval cards |
| `POST /api/approvals/{id}` | `decision` (approve or overrule), `choice`, `note` | The applied action |
| `GET /api/runs/{id}/incidents` | none | Incidents with evidence and suspected cause |
| `GET /api/runs/{id}/outcomes` | none | The Outcomes numbers |
| `GET /api/leads/{lead_id}` | `run_id` | Everything known about one lead, with its log rows and a brief |
| `GET /api/report-check` | none | The weekly report recomputed from raw tables, next to `weekly_report`, with a match flag per week |
| `GET /api/health` | none | Row counts per table, cache size, last run status, last error |

**Scenario presets returned by `/api/periods`**

| Preset | `period_start` | `period_end` |
| --- | --- | --- |
| Badge import | 2026-05-18 | 2026-05-24 |
| Missing demo MQLs | 2026-08-03 | 2026-08-16 |
| EMEA Slack failure | 2026-08-17 | 2026-08-30 |
| Departed ADs | 2026-08-31 | 2026-09-30 |
| Lead with no region | 2026-07-06 | 2026-07-19 |

**Access.** If the environment variable `APP_PASSWORD` is set, require HTTP basic auth on every route, accepting any username with that password. The data is case-study material and a public run button spends the API key.

## UI

One HTML file with inline CSS and vanilla JavaScript. No build step, no framework. Two tabs. The Run tab is the default and the one the demo lives in.

**Header (both tabs)**

- App name and a one-line description: "Follows every lead from form fill to a confirmed outcome."
- A persistent banner: "Replay of historical data. Messages and CRM writes are simulated."
- A small health indicator from `/api/health`.

**Run tab, top bar**

- Period picker: quarter buttons (Q2, Q3), month buttons (Apr to Sep), and a row of scenario preset buttons.
- The delivered-but-untouched scenario has no preset of its own. Any Q2 month shows it; use April.
- Live toggle, off by default, labelled "Call the model live (next run only)".
- Speed: normal or fast.
- Play button. While running it becomes Stop, and the simulated date and time tick beside it.
- Counters that update as the run goes: leads seen, checks failed, repaired automatically, awaiting approval, incidents open.

**Run tab, agent log (main column)**

- Newest row at the top. Poll `/api/runs/{id}/log?after=` every 500 ms.
- Each row: simulated timestamp, a coloured tag for `kind`, the title, and the lead or segment it concerns.
- Rows of kind `repair`, `nudge` and `escalation` show a "simulated" tag.
- Rows of kind `model_call` show the model, `cached` or `live`, and expand to show the agent's tool calls, results and final reasoning.
- Any row with a lead expands to the lead's detail from `/api/leads/{lead_id}`: who they are, what failed, what the watchdog did, and the brief.
- Rows of kind `approval_needed` render as a card in place: the question, the recommendation, confidence as a percentage, the reasoning, and two buttons, Approve and Overrule. Overrule opens a short list of alternatives and a note field. After a decision the card collapses to one line showing who decided what. A grouped card shows how many leads it covers, updates that count while pending, and expands to list them. An urgent card carries an "urgent" tag.
- Filter chips above the log: All, Repairs, Approvals, Incidents, Model calls.

**Run tab, side column**

- Open incidents, each with title, segment, date opened, affected leads, suspected cause or "Cause unknown", the matched changelog entry if any, and the recommended fix.
- Pending approvals count, linking to the cards.

**Outcomes tab**

Numbers produced by the selected run, in five small groups. No charts are required; one bar chart of leads by final state is optional.

| Group | Figures |
| --- | --- |
| The reported view | MQLs created, worked, worked rate, as the weekly report counts them; a "matches weekly\_report.csv" indicator from `/api/report-check` |
| What the watchdog found | Findings by check; missing leads (reached no one); misrouted leads, excluding newsletter; demo, contact and partner requests that never became MQLs, and other sign-ups with no MQL; disqualified, no reason recorded |
| What the watchdog did | Automatic repairs by type; approvals requested, approved, overruled; nudges and escalations sent; incidents opened |
| Speed of detection | For each incident: date first seen in this run, date the watchdog flagged it, and days it continued in this run |
| Agent health | Model calls, cached versus live, tokens, failures, share of agent proposals a human overruled |

**Wording rules for the Outcomes tab**

- Say "would have reached an active owner", never "recovered" or "worked". The replay cannot show what a seller would have done.
- Show the reported worked rate and a verified-engagement rate (seller activity logged in the window) side by side, labelled as two definitions.
- No dollar figure for lost pipeline.

**Look.** Clean and plain: system font, one accent colour, generous spacing, readable at screen-share resolution. Minimum 14 px text. Tags use colour plus a word, never colour alone.

## Tests and acceptance numbers

The tests exist to prove the app's numbers are the data's numbers. Run them with `pytest`; none of them calls the model.

**`test_report.py`**

- Recomputing created and worked per `week_start` from `mql_events` and `mql_status_history` equals `weekly_report` on all 27 weeks.
- Totals: 1,107 MQLs created, 347 worked.
- Q2 (April to June): 640 created, 230 worked. Q3 (July to September): 467 created, 117 worked.
- Spot check: the week of 2026-05-18 has 124 created and 19 worked.

**`test_checks.py`**

- Each check returns the expected count in the Deterministic checks table when run over the full period.
- The primary-finding table matches exactly, including 663 MQLs with no finding, of which 347 are worked.
- Every MQL with a primary finding other than "none" has `worked_reported = 0`.
- All 28 `owner_inactive` MQLs have a `territory_changes` row, and `new_ad` is active.
- All 71 `existing_customer` MQLs have a `cs_owner`.
- `missing_mql` returns 80: 28 on `frm_demo_v2`, 20 on `frm_contact_v2`, 20 newsletter, 12 buyer's guide.
- 112 MQLs are hand-raisers. The resolver has no lane tool, so none can get a lane decision from the model. The 3 hand-raisers in the queue each get a `notify_marketing_ops` action before any resolver job.
- Lead state: the 14 MQLs moved to Converted by `lead_routing_tool` never reach a terminal state from that change. The 19 disqualifications with no note are `dispositioned` and get no nudge.
- Third-case incidents on a full run: one per finding type, except `alert_failed`, which has one per channel (only `#mql-emea`). The `missing_mql` incident opens on 2026-08-06 and lists both rebuilt forms.

**`test_idempotent.py`**

- Running the same period twice within one run id writes no additional `actions` rows.
- Re-firing a check for a lead that already has the action returns early.

**`test_no_hindsight.py`**

- With the clock at 2026-08-17T23:59:59Z, no `alert_failed` finding exists and no EMEA incident is open.
- With the clock at 2026-08-18T09:00:00Z, the first `alert_failed` finding exists.
- By the end of 2026-08-18 the `#mql-emea` delivery incident is open, raised by the third failed alert in a row.
- No check or read tool returns a row dated after `now`.

**Run-level acceptance (checked by hand before the demo)**

1. A full two-quarter run in cached mode finishes in under 2 minutes at normal speed and under 20 seconds at fast.
2. The EMEA preset shows: first failed alert flagged on 2026-08-18, a direct message repair, a verify row, and an incident opened the same day whose suspected cause cites the 2026-08-18 Slack cleanup entry.
3. The missing-MQL preset shows: an MQL created for the first v2 demo request on 2026-08-06 (the first v2 contact request is 2026-08-05), and an incident naming the rebuilt forms and the 2026-08-04 migration entry.
4. The departed-AD preset shows 28 reassignments, each to the `new_ad` in `territory_changes`, and an incident recommending a fix to the routing tool's territory table.
5. The no-region preset shows at least one approval with high confidence and at least one "insufficient evidence" result.
6. A full run opens a newsletter incident with `matched_changelog` null and the words "cause unknown".
7. Approving and overruling a card both work, and both appear in the log and in Agent health.
8. Every simulated action is visibly tagged, and the banner is present on both tabs.
9. Killing the network mid-run in cached mode changes nothing.
10. A full run makes about 50 resolver jobs and fewer than 10 investigator jobs, and raises about 20 to 25 approval cards.
11. Approving a region-less account card reassigns every MQL already on it, and later MQLs on that account are routed by rule with no new card and no model call.

**Reference figures for the Outcomes tab on a full run**

| Figure | Value |
| --- | --- |
| MQLs with a delivery failure (no alert, failed alert, inactive owner, unowned queue) | 246 |
| MQLs delivered to an AD but belonging elsewhere (customer, no account, repeat) | 139 |
| Newsletter MQLs from 2026-07-01 with no other finding | 59 |
| Form fills with no MQL | 80, of which 48 demo and contact requests |
| MQLs marked Accepted or Working with no logged activity | 75 of 229 |
| Disqualified by a seller, no reason recorded | 19 of 118 |
| MQLs moved to Converted by the routing tool, not by a person | 14 |
| Days the EMEA alert failure ran in the data with no fix | 43 (2026-08-18 to 2026-09-30) |

## Run instructions and configuration

The app must run locally first. The case brief requires that the build runs on the presenter's machine and accepts run instructions in place of a link. Hosting and deployment are out of scope for this spec: do not add a Dockerfile, deployment config or any cloud-specific code.

**Local**

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export ANTHROPIC_API_KEY=...        # only needed for live calls or a cold cache
python load.py data/                # builds watchdog.db, imports cache.json if present
pytest                              # must pass before a demo
uvicorn app:app --port 8000
```

**Configuration (`config.yaml`)**

```yaml
response_window:
  hand_raiser_hours: 24
  default_business_days: 5
nudge_lead:
  hand_raiser_hours: 4
  default_business_days: 1
grace:
  alert_minutes: 10
  mql_minutes: 10
qualifying_forms: ["Request a demo", "Contact us", "Partner request",
                   "Newsletter sign-up", "Webinar registration", "Gated:*"]
auto_create_forms: ["Request a demo", "Contact us", "Partner request"]
hand_raiser_forms: ["Request a demo", "Partner request"]   # priority for MQLs the watchdog creates
import_batch_size: 10
personal_domains: ["gmail.com", "outlook.com", "hotmail.com", "yahoo.com",
                   "icloud.com", "proton.me"]    # wording of grouped cards only; no check or grouping uses it
auto_confidence: 0.9
anomaly:
  window_days: 14
  min_volume: 12                # tuned after the first full run; 8 was too noisy
  consecutive_failures: 3       # failed alerts in a row on one channel
third_case: 3                   # findings of one type before an incident opens
lane_incident_fixes:            # fixed recommendations; no model call
  existing_customer: "Route MQLs from customer accounts to the cs_owner at creation."
  repeat_mql: "Attach repeat sign-ups to the contact's open MQL instead of creating a new one."
  no_account: "Send sign-ups from personal addresses with no account to nurture, not to an AD."
models:
  resolver: claude-sonnet-5-5
  writer: claude-sonnet-5-5
  investigator: claude-opus-5-5
max_turns: 8
max_live_calls_per_run: 60
log_delay_ms: 40
escalation_contacts:            # placeholders; team.csv has no managers
  NA: sales-lead-na
  EMEA: sales-lead-emea
  APAC: sales-lead-apac
  LATAM: sales-lead-latam
marketing_ops_contact: marketing-ops
presets: [...]                  # the scenario buttons: name, period_start, period_end
```

Changing a response window, a channel contact or a threshold is a one-line edit here. That is deliberate: routine changes should not need an engineer.

**README must state**

- What the app is, in three sentences, and how to run it.
- That all writes are simulated, and what a production version would connect to.
- That model responses are cached by default and how to run live.
- The assumptions: escalation contacts are placeholders; business days ignore holidays; the newsletter cutoff on 2026-07-01 is unexplained by the changelog.

## Edge cases and implementation notes

These are the places where a reasonable implementation would go wrong without being told.

**After a simulated repair, history is counterfactual**

- Once the watchdog repairs a lead's delivery, the real data no longer says what would have happened next. Set the lead's state to `delivered` with a `simulated` flag and stop its clock: no nudge, no deadline escalation.
- Nudges and escalations apply only to leads with no delivery finding, where the historical status changes and activity are real.
- Without this rule every repaired lead escalates at its deadline and the log fills with several hundred false escalations.

**Log only what matters**

- A check that passes writes no log row. It increments the "leads seen" counter only.
- A lead that fails checks gets one `check_failed` row. Its title leads with the primary finding and names the others; every finding and its evidence is in `detail_json`.
- A full run should produce hundreds of log rows, not tens of thousands.

**List imports**

- Do not send 77 individual alerts for badge scans. Raise one grouped approval: how many MQLs arrived with no alert, split by fit tier and by whether they have an account, with a recommendation to route the fit A to C ones and send the rest to nurture.
- In the data, 11 of the 77 are fit C, 7 are fit D and 59 are unscored. 25 have an account (the 11 fit C, the 7 fit D and 7 unscored); 52 have none.
- Approve routes the MQLs that have an account with fit A to C (11 here) to that account's `ad_owner` as of the date, with an alert, and sends all others to nurture. Overrule offers two choices: nurture all, or route every MQL that has an account (25 here).
- The card covers every finding on those MQLs. The 22 badge scans in the queue do not go to the resolver.
- Treat any batch of 10 or more `list_import` MQLs within one hour as one import. All 77 share one timestamp, 2026-05-19T10:00:00Z.

**Grouped approvals**

- The 32 suppressed newsletter and buyer's guide submissions produce one approval per form, not 32. Group by `form_id` and reason, and add later cases to the open approval. The reason is set by rule: `no_account` when the contact has no account, otherwise `unknown`. `config.personal_domains` plays no part in the grouping; it only adds "from personal addresses" to the card's wording.
- Approve records the suppression as intended and stops flagging that form and reason. Overrule creates the missing MQLs and runs them through the normal lane checks.
- The 41 `no_account`-alone MQLs produce one approval per form (newsletter 28, buyer's guide 7, sanctions report 6), by rule and with no model call: "N sign-ups from personal addresses with no account; recommend nurture."
- Once a grouped card is decided, later matching cases in the run follow the stored decision. See Grouped approvals and stored decisions.

**Territory as of a date**

- `accounts.ad_owner` holds the current owner, after the 2026-09-01 changes. For a date before a `territory_changes.effective_date`, the owner is `old_ad`; on or after it, `new_ad`.
- `get_territory` and `owner_mismatch` must both use this rule.

**Country to region**

- Build the mapping at load time from `accounts`: each country's region is the one it appears with. Store it as a small table. Do not hardcode a list.

**Hand-raisers on customer accounts**

- A demo or partner request from an existing customer goes to the `cs_owner` and is copied to the `account_owner`. It is still marked urgent.

**Definitions used on the Outcomes tab**

- Reported worked: `worked_reported`, as in the weekly report.
- Verified engagement: an `ad_activity` row for the same contact with `mql_timestamp <= timestamp <= due_at`.
- Lead id: `submission_id` for form fills, `mql_id` for list imports. A missing-MQL lead has no `mql_id`.

**SQLite with a background thread**

- Open one connection per thread. Turn on WAL mode (`PRAGMA journal_mode=WAL`) so the UI can read while the run writes.
- Approvals can be decided after a run has finished. The endpoint must not depend on the run thread being alive.

**CSV file names**

- Accept both `accounts.csv` and names with a prefix such as `2d1d6207-accounts.csv`. Match on the suffix.

**Anthropic API**

- Read the key from `ANTHROPIC_API_KEY`. Add `.env` to `.gitignore`.
- A `.env` file exists at the repository root. Load it at start-up with a few lines of plain Python in `app.py` (no dotenv dependency); real environment variables win over it.
- If the API rejects a parameter for the chosen model, drop it; do not switch model silently. `temperature` is never sent.
- `.env` may name the key `ANTHROPIC_KEY`. The loader copies it to `ANTHROPIC_API_KEY` when that is unset.
- Python 3.11 or later.

**Anomaly detector tuning (untested)**

- The thresholds in this spec have not been run against the data. After the first full run, print every incident it opens.
- The two reference incidents must be there. If small segments produce more than a handful of others, raise `min_volume` until they stop, and record the value chosen in the README.
- Done after the first full run: at 8, four small segments (a LATAM channel and region, two gated forms) opened worked-rate incidents. `min_volume` is now 12, which leaves the newsletter collapse and the EMEA failure.
- An owner-region worked-rate incident that starts after a delivery incident on the same region's channel is the same fault. Link it to the open incident; do not call the investigator twice.

**Plain alert template (when no model brief is generated)**

```
New lead: {first_name} {last_name}, {title} at {account_name} ({country})
Form: {form_name} on {date}. Fit tier {fit_tier}. Respond by {due_at}.
Why you are getting this directly: {reason}
```

**Repository**

- Keep the repository private. The CSVs are case-study material.

## Build order

Build in this order so there is something to demo at every stage. Steps 1 and 2 are the contract; do them first, alone, before splitting work.

1. **Contract.** `db.py` with the full schema, the `Finding` dataclass, the log row shape, `config.yaml`. About 30 minutes.
2. **Load.** `load.py` and `test_report.py`. Stop here until the weekly report reproduces.

Then four workstreams can run in parallel, one subagent each:

| Workstream | Files | Done when |
| --- | --- | --- |
| A. Checks | `checks.py`, `anomalies.py`, `test_checks.py` | Expected counts pass |
| B. Replay and repairs | `replay.py`, `repairs.py`, `policy.py`, `test_idempotent.py`, `test_no_hindsight.py` | A full run in the terminal prints a correct log with the agent stubbed out |
| C. Agent | `agent.py`, `tools.py`, cache (`prompts.py` is done) | Resolver and investigator return sensible results on the reference cases; cache hits on a second run |
| D. API and UI | `app.py`, `static/index.html`, `outcomes.py` | Play, log polling, approval cards and the Outcomes tab work against a stubbed run |

**Stubs that let the workstreams proceed independently**

- B calls `agent.resolve(finding)` and `agent.investigate(candidate)`. Until C lands, these return a fixed approval request.
- D reads only the `log`, `approvals`, `incidents` and `actions` tables. A seed script that inserts 30 sample rows is enough to build the UI.

**Integration, in this order**

1. A into B: real findings drive real repairs.
2. C into B: real agent calls replace the stubs. Warm the cache with one full live run.
3. D onto the real run. Walk through the nine run-level acceptance checks.
4. Final check: run from a clean clone using only the README instructions.

**If time runs short, cut in this order**

1. The optional bar chart on the Outcomes tab.
2. The filter chips above the log.
3. The on-demand brief in the lead detail.
4. Third-case incidents for the lane-type findings (`existing_customer`, `repeat_mql`, `no_account`).

Do not cut the weekly report test, the simulated tags, the approval card, or the "cause unknown" incident. Those four carry the argument.

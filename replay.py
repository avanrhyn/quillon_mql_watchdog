"""The replay engine: one time-ordered stream of events and a simulated clock.

    python replay.py                         full two quarters, cached model calls
    python replay.py --start 2026-08-17 --end 2026-08-30 --live
    python replay.py --live --no-guard       warm the model-call cache before a demo

For each lead the flow is: an event arrives, the checks run, a failed check
triggers a rule-based repair or an agent job, the result is verified, and
everything is written to the log the UI polls. Checks only ever see data dated
at or before the clock.

Routing rows are not events of their own: routing lands 40 seconds after the
MQL and is read when the lead is settled.
"""

import heapq
import json
import os
import sys
import threading
import time
from collections import Counter, defaultdict
from dataclasses import asdict

import anomalies
import checks
import repairs
import tools
from db import config, connect, load_env, write_log

# Tests and offline demos set this to a stand-in with the same three functions as agent.py.
agent_module = None

OPEN_STATES = ("created", "delivered", "claimed")
LANE_FINDINGS = ("existing_customer", "repeat_mql", "no_account")

# The historical tables as events, in the order they are merged at equal times.
SOURCES = [
    ("form_submitted", "SELECT submission_id AS lead_id, contact_id, timestamp AS at FROM form_submissions"),
    ("mql_created", "SELECT mql_id, lead_id, contact_id, source, nudge_at, due_at, mql_timestamp AS at FROM mql_events"),
    ("alert_result", "SELECT mql_id, channel, delivered, sent_at AS at FROM notifications_log"),
    ("status_changed", "SELECT mql_id, new_status, changed_by, changed_at AS at FROM mql_status_history"
                       " WHERE old_status IS NOT NULL"),
    ("seller_activity", "SELECT contact_id, timestamp AS at FROM ad_activity"),
    ("team_change", "SELECT user_id, name, end_date || 'T00:00:00Z' AS at FROM team WHERE end_date IS NOT NULL"),
    ("territory_change", "SELECT count(*) AS accounts, effective_date || 'T00:00:00Z' AS at"
                         " FROM territory_changes GROUP BY effective_date"),
    ("system_change", "SELECT owner, change, date || 'T00:00:00Z' AS at FROM marketing_ops_changelog"),
]

SENTENCES = {
    "no_alert": "No alert was sent for this MQL",
    "alert_failed": "Alert to {channel} failed: {error}",
    "owner_inactive": "Owner {owner} left the team on {end_date}",
    "owner_mismatch": "Routed to {assigned_to}, but the territory owner is {territory_owner}",
    "unowned_queue": "Routed to the queue, not to a person ({reason})",
    "existing_customer": "Contact belongs to customer account {account_id}",
    "repeat_mql": "Repeat sign-up: MQL number {nth_for_contact} for this contact",
    "no_account": "Contact has no account ({email_domain})",
    "missing_mql": "'{form_name}' form fill produced no MQL",
}
# What the cases behind an incident may have in common.
SHARED = {
    "missing_mql": ["form_name", "form_id"], "owner_inactive": ["owner"],
    "alert_failed": ["channel", "error"], "unowned_queue": ["reason"], "no_alert": ["source"],
    "existing_customer": ["account_id"], "no_account": ["email_domain"],
}


class Run:
    """The state of one replay. Plain data; the functions below do the work."""

    def __init__(self, db, run_id, period_start, period_end, live, delay, guard, stop, agent, echo):
        self.db, self.id, self.live, self.delay, self.guard = db, run_id, live, delay, guard
        self.stop, self.agent, self.echo = stop, agent, echo
        self.start, self.end = period_start + "T00:00:00Z", period_end + "T23:59:59Z"
        self.now, self.quiet = self.start, True
        self.heap, self.sequence = [], 0
        self.pending = set()                 # leads waiting for their alert or the grace period
        self.checked = set()                 # leads whose checks have run
        self.cases = defaultdict(list)       # incident key -> findings counted so far
        self.incident_of = {}                # lead_id -> the incident key its failure belongs to
        self.streak = Counter()              # channel -> failed alerts in a row
        self.briefs = {}                     # lead_id -> brief text, so a lead gets one writer job
        self.leads_seen = self.live_jobs = 0


def schedule(run, at, kind, row):
    run.sequence += 1
    order = [name for name, _ in SOURCES].index(kind) if kind in dict(SOURCES) else len(SOURCES)
    heapq.heappush(run.heap, (at, order, run.sequence, kind, row))


def build_events(run):
    """Load the history up to the end of the period, plus an end-of-day tick for each day in it."""
    for kind, sql in SOURCES:
        for row in run.db.execute(sql).fetchall():
            if row["at"] <= run.end:
                schedule(run, row["at"], kind, dict(row))
    day = run.start
    while day <= run.end:
        schedule(run, day[:10] + "T23:59:59Z", "end_of_day", {})
        day = checks.plus(day, days=1)


# ---- events ----

def on_form_submitted(run, row):
    run.db.execute("INSERT OR IGNORE INTO leads (run_id, lead_id, contact_id, created_at, state)"
                   " VALUES (?, ?, ?, ?, 'submitted')", (run.id, row["lead_id"], row["contact_id"], row["at"]))
    if not run.quiet:
        run.leads_seen += 1
        schedule(run, checks.plus(row["at"], minutes=config["grace"]["mql_minutes"]), "check_missing_mql", row)


def on_mql_created(run, row):
    run.db.execute(
        "INSERT INTO leads (run_id, lead_id, mql_id, contact_id, created_at, state)"
        " VALUES (?, ?, ?, ?, ?, 'created') ON CONFLICT (run_id, lead_id)"
        " DO UPDATE SET mql_id = excluded.mql_id, state = 'created'",
        (run.id, row["lead_id"], row["mql_id"], row["contact_id"], row["at"]))
    if not run.quiet:
        if row["source"] == "list_import":
            run.leads_seen += 1
        run.pending.add(row["lead_id"])
        schedule(run, checks.plus(row["at"], minutes=config["grace"]["alert_minutes"]), "settle", row)


def on_alert_result(run, row):
    if run.quiet:
        return
    run.streak[row["channel"]] = 0 if row["delivered"] else run.streak[row["channel"]] + 1
    lead = run.db.execute("SELECT lead_id FROM leads WHERE run_id = ? AND mql_id = ?",
                          (run.id, row["mql_id"])).fetchone()
    if lead:
        settle(run, lead["lead_id"])


def on_settle(run, row):
    settle(run, row["lead_id"])     # no alert arrived within the grace period


def on_status_changed(run, row):
    """Only a change made by an AD or AE counts. A change by a tool is never an outcome."""
    if row["changed_by"] not in ("ad", "ae"):
        return
    state = "dispositioned" if row["new_status"] == "Disqualified" else "claimed"
    run.db.execute(
        "UPDATE leads SET state = ? WHERE run_id = ? AND mql_id = ? AND simulated = 0"
        " AND state NOT IN ('engaged', 'dispositioned', 'rerouted')", (state, run.id, row["mql_id"]))


def on_seller_activity(run, row):
    run.db.execute(
        "UPDATE leads SET state = 'engaged' WHERE run_id = ? AND contact_id = ? AND mql_id IS NOT NULL"
        " AND simulated = 0 AND created_at <= ? AND state NOT IN ('dispositioned', 'rerouted')",
        (run.id, row["contact_id"], row["at"]))


def on_team_change(run, row):
    """Someone left. Re-check the open leads they still own."""
    if run.quiet:
        return
    owned = run.db.execute(
        "SELECT l.lead_id FROM leads l JOIN routing_log r ON r.mql_id = l.mql_id"
        " WHERE l.run_id = ? AND r.assigned_to = ? AND l.simulated = 0 AND l.created_at >= ?"
        f" AND l.state IN {OPEN_STATES}", (run.id, row["user_id"], run.start)).fetchall()
    write_log(run.db, run.id, run.now, "info",
              f"Team change: {row['user_id']} ({row['name']}) is no longer on the team;"
              f" re-checking {repairs.plural(len(owned), 'open lead')}")
    for lead in owned:
        run.pending.add(lead["lead_id"])
        settle(run, lead["lead_id"])


def on_territory_change(run, row):
    if not run.quiet:
        write_log(run.db, run.id, run.now, "info",
                  f"Territory change takes effect: {repairs.plural(row['accounts'], 'account')} moved to a new AD")


def on_system_change(run, row):
    if not run.quiet:
        write_log(run.db, run.id, run.now, "info", f"Changelog ({row['owner']}): {row['change']}",
                  detail={"changelog": row})


def on_check_missing_mql(run, row):
    lead = repairs.lead_info(run.db, row["lead_id"], run.now)
    finding = checks.missing_mql(run.db, lead, run.now)
    if not finding:
        return
    remember_findings(run, lead, [finding])
    if lead["form_name"] in config["auto_create_forms"]:
        log_findings(run, lead, [finding])
        repairs.create_mql(run.db, run.id, run.now, lead, brief=brief_for(run, lead))
        count_case(run, lead, finding)
        return
    # Another form: it looks like a deliberate filter, so ask once per form and reason.
    key = f"missing_mql:{lead['form_id']}:{'unknown' if lead['account'] else 'no_account'}"
    decided = repairs.decision_for(run.db, run.id, key)
    if decided and decided["action"] == "suppress":
        return                      # a person said this is intended: stop flagging it
    log_findings(run, lead, [finding])
    repairs.group_card(run.db, run.id, run.now, "suppressed", key, lead)


def on_nudge(run, row):
    lead, owner = open_lead(run, row["lead_id"])
    if lead:
        repairs.nudge(run.db, run.id, run.now, lead, owner)


def on_deadline(run, row):
    lead, owner = open_lead(run, row["lead_id"])
    if lead:
        repairs.escalate_deadline(run.db, run.id, run.now, lead, owner)


def open_lead(run, lead_id):
    """The lead and its owner, if it still has no outcome and its history is real."""
    state = run.db.execute("SELECT state, simulated FROM leads WHERE run_id = ? AND lead_id = ?",
                           (run.id, lead_id)).fetchone()
    if state["simulated"] or state["state"] not in OPEN_STATES:
        return None, None
    lead = repairs.lead_info(run.db, lead_id, run.now)
    return lead, checks.routing_of(run.db, lead["mql_id"], run.now)["assigned_to"]


def on_end_of_day(run, row):
    """Run the anomaly detector and refresh the size of the incidents it opened earlier."""
    db = run.db
    for candidate in anomalies.detect(db, run.now):
        key = (candidate["segment"], candidate["metric"])
        if not incident_id(run, key):
            leads = anomalies.affected(db, *key, candidate["began"], run.now)
            open_incident(run, key, "anomaly", candidate, leads)
    for incident in db.execute("SELECT id, segment, metric, evidence_json FROM incidents"
                               " WHERE run_id = ? AND source = 'anomaly'", (run.id,)).fetchall():
        evidence = json.loads(incident["evidence_json"])
        leads = anomalies.affected(db, incident["segment"], incident["metric"], evidence["began"], run.now)
        evidence["latest"] = run.now
        if anomalies.streak_start(db, incident["segment"], incident["metric"], run.now) == evidence["began"]:
            db.execute("UPDATE incidents SET affected_leads = ?, evidence_json = ? WHERE id = ?",
                       (len(leads), json.dumps(evidence), incident["id"]))     # still failing


HANDLERS = {
    "form_submitted": on_form_submitted, "mql_created": on_mql_created, "alert_result": on_alert_result,
    "status_changed": on_status_changed, "seller_activity": on_seller_activity,
    "team_change": on_team_change, "territory_change": on_territory_change,
    "system_change": on_system_change, "settle": on_settle, "check_missing_mql": on_check_missing_mql,
    "nudge": on_nudge, "deadline": on_deadline, "end_of_day": on_end_of_day,
}


# ---- one lead: check, repair, verify ----

def settle(run, lead_id):
    """The alert has arrived, or the grace period has passed: run every check and act on the result."""
    if lead_id not in run.pending:
        return
    run.pending.discard(lead_id)
    run.checked.add(lead_id)
    db = run.db
    lead = repairs.lead_info(db, lead_id, run.now)
    findings = checks.run_all(db, lead, run.now)
    remember_findings(run, lead, findings)
    if not findings:
        # Delivered to a valid, active owner. From here the historical record is real,
        # so follow it to an outcome.
        db.execute("UPDATE leads SET state = 'delivered' WHERE run_id = ? AND lead_id = ? AND state = 'created'",
                   (run.id, lead_id))
        for kind, at in (("nudge", lead["nudge_at"]), ("deadline", lead["due_at"])):
            if run.now < at <= run.end:
                schedule(run, at, kind, {"lead_id": lead_id})
        return
    log_findings(run, lead, findings)
    repair(run, lead, findings)
    for finding in findings:
        count_case(run, lead, finding)


def remember_findings(run, lead, findings):
    summary = [{"check": f.check, "summary": SENTENCES[f.check].format(**f.evidence)} for f in findings]
    run.db.execute("UPDATE leads SET primary_finding = ?, findings_json = ? WHERE run_id = ? AND lead_id = ?",
                   (checks.primary(findings), json.dumps(summary), run.id, lead["lead_id"]))


def log_findings(run, lead, findings):
    """One log row per lead. Every finding is in the detail; the title leads with the primary one."""
    first = checks.primary(findings)
    sentences = {f.check: SENTENCES[f.check].format(**f.evidence) for f in findings}
    also = [check for check in sentences if check != first]
    title = sentences[first] + (f" (also: {', '.join(also)})" if also else "")
    repairs.say(run.db, run.id, run.now, "check_failed", title, lead,
                {"primary": first, "findings": [asdict(f) for f in findings]})


def repair(run, lead, findings):
    """One coherent repair per lead: decide the destination first, then deliver once."""
    db, now = run.db, run.now
    found = {f.check: f for f in findings}

    if "no_alert" in found and lead["source"] == "list_import" and import_size(run, lead) >= config["import_batch_size"]:
        return repairs.group_card(db, run.id, now, "import", f"no_alert:import:{lead['created_at'][:13]}", lead)

    # 1. Lane: does this lead belong with an AD at all?
    if "existing_customer" in found:
        return repairs.hand_to_customer_success(
            db, run.id, now, lead, "the lead's account is an existing customer", brief_for(run, lead))
    if "repeat_mql" in found:
        if repairs.attach_to_open_followup(db, run.id, now, lead).get("verified"):
            return

    # 2. Owner: is there a valid person to deliver to?
    if "unowned_queue" in found:
        return resolve_queue(run, lead, found["unowned_queue"])
    stale = found.get("owner_inactive") or found.get("owner_mismatch")
    if stale:
        owner = checks.territory_owner(db, lead["account"]["account_id"], now) if lead["account"] else None
        old = checks.routing_of(db, lead["mql_id"], now)["assigned_to"]
        if owner:
            return repairs.reassign_owner(
                db, run.id, now, lead, owner, "rule", "territory record",
                why=f"it was routed to {old}, who no longer owns this account", brief=brief_for(run, lead))
        return fallback(run, lead, f"The owner {old} is no longer valid and no territory record names another.")

    # 3. Delivery: the destination is right, the alert never arrived.
    if "alert_failed" in found or "no_alert" in found:
        owner = checks.routing_of(db, lead["mql_id"], now)["assigned_to"]
        reason = ("the channel alert failed ({error})".format(**found["alert_failed"].evidence)
                  if "alert_failed" in found else "no alert was sent for this MQL")
        return repairs.send_direct_message(db, run.id, now, lead, owner, reason, brief=brief_for(run, lead))

    if "no_account" in found:       # no account and nothing else wrong
        return repairs.group_card(db, run.id, now, "no_account", f"no_account:{lead['form_id']}", lead)
    if "repeat_mql" not in found:
        return fallback(run, lead, "No repair is defined for: " + ", ".join(found))


def fallback(run, lead, why, key=None, grouped=False):
    """No rule and no agent answer: a person decides."""
    return repairs.ask_human(
        run.db, run.id, run.now, key or f"fallback:{lead['lead_id']}", lead,
        question=f"{why} What should happen to it?", recommendation="Leave with marketing ops",
        action={"action": "set_lane", "lane": "marketing_ops"},
        options=[{"label": "Send to nurture", "action": {"action": "set_lane", "lane": "nurture"}}],
        grouped=grouped)


def import_size(run, lead):
    """How many list-import MQLs arrived in the hour up to this one."""
    return run.db.execute(
        "SELECT count(*) FROM mql_events WHERE source = 'list_import' AND mql_timestamp > ?"
        " AND mql_timestamp <= ?", (checks.plus(lead["created_at"], hours=-1), run.now)).fetchone()[0]


def resolve_queue(run, lead, finding):
    """A lead in the unowned queue. The resolver proposes an owner; a person approves."""
    db, now = run.db, run.now
    if lead["hand_raiser"]:
        repairs.notify_marketing_ops(db, run.id, now, lead, "a hand-raiser landed in the unowned queue")
    account = lead["account"]
    # A region-less account gets one job and one card; later MQLs on it follow that card.
    key = (f"unowned_queue:account:{account['account_id']}" if account
           else f"unowned_queue:lead:{lead['lead_id']}")
    if repairs.join_card(db, run.id, now, key, lead):
        return
    subject = (f"account {account['account_name']} ({account['account_id']})" if account
               else f"queue lead {lead['lead_id']}")
    proposal = job(run, "resolver", lead,
                   lambda log: run.agent.resolve(db, asdict(finding), now, run.live, log))
    kind = proposal["action"] if proposal else None

    if kind == "reassign_owner":
        return repairs.reassign_owner(
            db, run.id, now, lead, proposal["user_id"], "agent", "agent proposal",
            why="this lead sat in the unowned queue and you were proposed as its owner",
            confidence=proposal["confidence"], reasoning=proposal["reasoning"], group_key=key)
    if kind == "request_approval":
        named = [row["user_id"] for row in db.execute("SELECT user_id FROM team WHERE role = 'AD'")
                 if row["user_id"] in str(proposal["recommendation"]) and checks.is_active(db, row["user_id"], now)]
        if named:
            return repairs.ask_about_owner(db, run.id, now, lead, named[0], proposal["confidence"],
                                           proposal["reasoning"], key)
        return fallback(run, lead, proposal["question"], key, grouped=bool(account))
    if kind == "insufficient_evidence" and not account and not lead["hand_raiser"]:
        return repairs.group_card(db, run.id, now, "insufficient", "unowned_queue:insufficient", lead)
    why = ("Nothing points to a region for" if kind == "insufficient_evidence"
           else "The resolver could not decide who should own")
    return fallback(run, lead, f"{why} {subject}.", key, grouped=bool(account))


# ---- agent jobs: one try, a cost guard, one log row ----

def job(run, name, lead, call):
    """Run one agent job and log it. Any failure returns None; the caller then asks a human."""
    db = run.db
    detail = {"job": name, "model": config["models"][name], "steps": [], "result": None}
    if run.guard and run.live_jobs >= config["max_live_calls_per_run"]:
        detail.update(source="skipped", error="cost guard: the live job limit for this run was reached")
    else:
        def log(job_name, model, source, tool, tool_input, output):
            detail["steps"].append({"tool": tool, "input": tool_input, "output": output, "source": source})
        db.commit()                      # do not hold a write lock while waiting for the model
        writes, raised = db.total_changes, False
        tokens = dict(getattr(run.agent, "usage", {}))      # agent.py keeps running totals
        try:
            detail["result"] = call(log)
            if detail["result"] is None:
                detail["error"] = "the model did not finish with an action"
            elif isinstance(detail["result"], dict) and detail["result"].get("error"):
                detail["error"], detail["result"] = detail["result"]["error"], None
        except Exception as error:       # API error, network down on a cache miss, anything else
            detail["error"] = f"{type(error).__name__}: {error}"[:300]
            raised = True
        # agent.py writes to the cache only after a real request. A job that raised is counted
        # as live too: cached replies do not raise, so a request was at least attempted.
        live = db.total_changes > writes or raised
        run.live_jobs += live
        detail["source"] = "live" if live else "cached"
        for name_, before in tokens.items():
            detail[name_] = run.agent.usage[name_] - before

    result = detail["result"]
    if "error" in detail:
        outcome = "failed, a person will decide: " + detail["error"]
    elif name == "writer":
        outcome = "wrote the lead brief"
    elif result["action"] == "reassign_owner":
        outcome = f"proposes {result['user_id']}, confidence {result['confidence']}"
    elif result["action"] == "open_incident":
        outcome = result["suspected_cause"]
    else:
        outcome = result["action"].replace("_", " ")
    repairs.say(db, run.id, run.now, "model_call",
                f"{name.capitalize()} ({detail['model']}, {detail['source']}): {outcome}", lead, detail)
    return result


def brief_for(run, lead):
    """The model writes the brief for a hand-raiser that gets a repair. Others use the template."""
    if not lead["hand_raiser"]:
        return None
    if lead["lead_id"] not in run.briefs:
        facts = tools.get_lead(run.db, run.now, lead["lead_id"])
        text = job(run, "writer", lead, lambda log: {"brief": run.agent.write_brief(run.db, facts, run.live)})
        run.briefs[lead["lead_id"]] = text["brief"] if text else None
    return run.briefs[lead["lead_id"]]


# ---- incidents: fix the fault, not the lead ----

def incident_id(run, key):
    row = run.db.execute("SELECT id FROM incidents WHERE run_id = ? AND segment = ? AND metric = ?",
                         (run.id, *key)).fetchone()
    return row["id"] if row else None


def count_case(run, lead, finding):
    """The third-case rule: the third finding of one type opens an incident."""
    check = "owner_inactive" if finding.check == "owner_mismatch" else finding.check
    if check == "missing_mql" and lead["form_name"] not in config["auto_create_forms"]:
        return                           # suppressed forms are handled by their approval card
    if check == "alert_failed":          # by channel, on failures in a row
        channel = finding.evidence["channel"]
        key = (f"channel:{channel}", "delivery")
        ready = run.streak[channel] >= config["anomaly"]["consecutive_failures"]
    else:
        key = (check, "findings")
        ready = len(run.cases[key]) + 1 >= config["third_case"]
    if lead["lead_id"] in [f.lead_id for f in run.cases[key]]:
        return                           # inactive and mismatch are the same case
    run.cases[key].append(finding)
    run.incident_of.setdefault(lead["lead_id"], key)
    existing = incident_id(run, key)
    if existing:
        run.db.execute("UPDATE incidents SET affected_leads = ?, evidence_json = ? WHERE id = ?",
                       (len(run.cases[key]), json.dumps(case_evidence(run, key, check)), existing))
    elif ready:
        open_incident(run, key, "third_case", case_evidence(run, key, check),
                      [f.lead_id for f in run.cases[key]])


def case_evidence(run, key, check):
    cases = run.cases[key]
    shared = {name: dict(Counter(str(f.evidence.get(name)) for f in cases)) for name in SHARED.get(check, [])}
    return {"finding": check, "segment": key[0], "metric": key[1], "cases_so_far": len(cases),
            "began": cases[0].at, "latest": cases[-1].at, "shared": shared}


def open_incident(run, key, source, evidence, leads):
    """Open one incident. Delivery faults and anomalies are investigated; lane faults use a template."""
    db, now = run.db, run.now
    segment, metric = key
    check = evidence.get("finding")
    fields = {"title": f"Recurring finding: {check}" if check else f"{metric.capitalize()} rate fell to zero: {segment}",
              "suspected_cause": None, "confidence": None, "matched_changelog": None, "recommended_fix": None}
    parent = parent_incident(run, leads) if source == "anomaly" else None

    if parent:
        fields["suspected_cause"] = f"Same fault as incident #{parent['id']}: {parent['title']}"
        fields["recommended_fix"] = parent["recommended_fix"]
    elif check in LANE_FINDINGS:
        fields["suspected_cause"] = "A routing rule sends these leads to an AD although they belong elsewhere."
        fields["recommended_fix"] = config["lane_incident_fixes"][check]
    else:
        candidate = dict(evidence, source=source, sample_leads=leads[:2] + leads[-2:] if len(leads) > 4 else leads)
        proposal = job(run, "investigator", None,
                       lambda log: run.agent.investigate(db, candidate, now, run.live, log))
        if proposal:
            fields.update({name: proposal[name] for name in fields})
        else:
            fields["suspected_cause"] = "Not investigated: the model call failed. A person has been asked."
            repairs.ask_human(
                db, run.id, now, f"incident:{segment}:{metric}", None,
                question=f"The investigator could not run for '{fields['title']}'. Who looks into the cause?",
                recommendation=f"Assign to {config['marketing_ops_contact']}", action={"action": "none"},
                options=[{"label": "Dismiss: not a real fault", "action": {"action": "none"}}], grouped=True)

    cursor = db.execute(
        "INSERT INTO incidents (run_id, opened_at, source, segment, metric, title, evidence_json,"
        " suspected_cause, confidence, matched_changelog, recommended_fix, parent_incident_id,"
        " affected_leads, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
        (run.id, now, source, segment, metric, fields["title"], json.dumps(evidence),
         fields["suspected_cause"], fields["confidence"], fields["matched_changelog"],
         fields["recommended_fix"], parent["id"] if parent else None, len(leads)))
    write_log(db, run.id, now, "incident", f"Incident opened: {fields['title']}",
              detail={"incident_id": cursor.lastrowid, "segment": segment, "metric": metric, "source": source,
                      "suspected_cause": fields["suspected_cause"],
                      "matched_changelog": fields["matched_changelog"]})


def parent_incident(run, leads):
    """An anomaly whose leads mostly belong to an open incident is the same fault, not a new one."""
    db = run.db
    # 1. Most of its leads never got their alert, and an open delivery incident covers them.
    #    This reads the raw data, so it also works when the failure began before the period.
    for incident in db.execute(
            "SELECT id, title, recommended_fix, segment FROM incidents WHERE run_id = ?"
            " AND metric = 'delivery' AND parent_incident_id IS NULL ORDER BY id", (run.id,)).fetchall():
        began = anomalies.streak_start(db, incident["segment"], "delivery", run.now)
        undelivered = set(anomalies.affected(db, incident["segment"], "delivery", began, run.now)) if began else set()
        if len(undelivered & set(leads)) * 2 > len(leads):
            return incident
    # 2. Most of the leads this run checked were counted towards one incident.
    checked = [lead for lead in leads if lead in run.checked]
    keys = Counter(run.incident_of[lead] for lead in checked if lead in run.incident_of)
    if not keys:
        return None
    key, count = keys.most_common(1)[0]
    if count * 2 <= len(checked):
        return None
    return db.execute("SELECT id, title, recommended_fix FROM incidents WHERE run_id = ? AND segment = ?"
                      " AND metric = ?", (run.id, *key)).fetchone()


# ---- the clock ----

def play(run):
    """Walk the clock from event to event until the period ends or someone stops the run."""
    db = run.db
    build_events(run)
    last_row = db.execute("SELECT coalesce(max(id), 0) FROM log").fetchone()[0]
    while run.heap and not run.stop.is_set():
        at, _, _, kind, row = heapq.heappop(run.heap)
        if at > run.end:
            break
        run.now, run.quiet = at, at < run.start
        writes = db.total_changes
        HANDLERS[kind](run, row)
        if kind != "end_of_day" and (run.quiet or db.total_changes == writes):
            continue
        db.execute("UPDATE runs SET clock = ?, leads_seen = ?, live_jobs = ? WHERE id = ?",
                   (run.now, run.leads_seen, run.live_jobs, run.id))
        db.commit()
        new_rows = db.execute("SELECT id, sim_time, kind, lead_id, title FROM log WHERE run_id = ? AND id > ?",
                              (run.id, last_row)).fetchall()
        if new_rows:
            last_row = new_rows[-1]["id"]
            if run.echo:
                for r in new_rows:
                    print(f"{r['sim_time']}  {r['kind']:16} {r['lead_id'] or '':8} {r['title']}")
            # Pace the stream so the UI shows it arriving.
            run.stop.wait(run.delay * len(new_rows))
    return "stopped" if run.stop.is_set() else "done"


def run_period(run_id, period_start, period_end, live=False, speed="normal", guard=True,
               stop=None, agent=None, echo=False, db=None):
    """Run one replay to the end, in the calling thread."""
    db = db or connect()
    agent = agent or agent_module
    if agent is None:
        # agent.py builds its client on import and needs a key to exist. A cached run needs
        # no real key; a live call without one fails and becomes a human approval.
        load_env()
        os.environ.setdefault("ANTHROPIC_API_KEY", "not-set")
        import agent
    delay = 0 if speed == "fast" else config["log_delay_ms"] / 1000
    run = Run(db, run_id, period_start, period_end, live, delay, guard, stop or threading.Event(), agent, echo)
    try:
        status, error = play(run), None
    except Exception as failure:         # leave a trace the UI can show
        db.rollback()
        status, error = "failed", f"{type(failure).__name__}: {failure}"
        if echo:
            raise
    db.execute("UPDATE runs SET status = ?, error = ?, clock = ?, leads_seen = ?, live_jobs = ? WHERE id = ?",
               (status, error, run.now, run.leads_seen, run.live_jobs, run_id))
    db.commit()
    return run


def new_run(db, period_start, period_end, live):
    cursor = db.execute(
        "INSERT INTO runs (started_at, period_start, period_end, live, status, clock)"
        " VALUES (datetime('now'), ?, ?, ?, 'running', ?)",
        (period_start, period_end, int(live), period_start + "T00:00:00Z"))
    db.commit()
    return cursor.lastrowid


# Only one run is active at a time. Starting a new one stops the old one.
current = {"thread": None, "stop": None}


def start(db, period_start, period_end, live=False, speed="normal"):
    """Start a run in a background thread and return its id."""
    stop_current()
    run_id = new_run(db, period_start, period_end, live)
    stop = threading.Event()
    thread = threading.Thread(target=run_period, args=(run_id, period_start, period_end, live, speed),
                              kwargs={"stop": stop}, daemon=True)
    current.update(thread=thread, stop=stop)
    thread.start()
    return run_id


def stop_current():
    if current["thread"] and current["thread"].is_alive():
        current["stop"].set()
        current["thread"].join(timeout=30)


def data_range(db):
    row = db.execute("SELECT min(timestamp), max(timestamp) FROM form_submissions").fetchone()
    return row[0][:10], row[1][:10]


if __name__ == "__main__":
    args = sys.argv[1:]
    db = connect()
    first, last = data_range(db)
    period_start = args[args.index("--start") + 1] if "--start" in args else first
    period_end = args[args.index("--end") + 1] if "--end" in args else last
    live = "--live" in args
    run_id = new_run(db, period_start, period_end, live)
    began = time.time()
    run = run_period(run_id, period_start, period_end, live, speed="fast",
                     guard="--no-guard" not in args, echo=True, db=db)
    counts = db.execute("SELECT kind, count(*) FROM log WHERE run_id = ? GROUP BY kind ORDER BY kind", (run_id,))
    print(f"\nRun {run_id}: {period_start} to {period_end}, {time.time() - began:.1f}s,"
          f" {run.leads_seen} leads, {run.live_jobs} live model jobs")
    for kind, n in counts:
        print(f"  {kind:18}{n:>6}")
    for i in db.execute("SELECT opened_at, source, segment, metric, title, matched_changelog, parent_incident_id"
                        " FROM incidents WHERE run_id = ? ORDER BY id", (run_id,)):
        print(f"  incident {i['opened_at'][:10]} [{i['source']}] {i['segment']} / {i['metric']}: {i['title']}"
              f" | changelog: {i['matched_changelog']} | parent: {i['parent_incident_id']}")
